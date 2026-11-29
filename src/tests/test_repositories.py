from unittest.mock import MagicMock, create_autospec

import pytest
from sqlalchemy.engine import Result
from sqlalchemy.ext.asyncio import AsyncSession

from src.modules.common.exceptions import NotFoundError
from src.modules.common.types import OwnerScope
from src.modules.db.models import Episode, Podcast
from src.modules.db.repositories import FileRepository
from src.tests.factories import make_file


class TestFileRepository:
    @pytest.mark.parametrize("parent", [Episode, Podcast])
    async def test_get_cover_for__reads_only_cover_metadata_for_the_owner(
        self, parent: type[Episode] | type[Podcast]
    ) -> None:
        media_file = make_file(id=7)
        session = create_autospec(AsyncSession, instance=True, spec_set=True)
        result = create_autospec(Result, instance=True, spec_set=True)
        result.one_or_none.return_value = (42, media_file)
        session.execute.return_value = result

        found = await FileRepository(session, scope=OwnerScope(3)).get_cover_for(parent, 42)

        assert found is media_file
        session.execute.assert_awaited_once()
        statement = session.execute.await_args.args[0]
        sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
        columns = sql.partition("\nFROM ")[0].removeprefix("SELECT ").split(", ")
        assert {column.partition(" AS ")[0].strip() for column in columns} == {
            f"{parent.__tablename__}.id",
            "media_files.id",
            "media_files.type",
            "media_files.path",
            "media_files.source_url",
            "media_files.public",
            "media_files.hash",
        }
        assert (
            f"LEFT OUTER JOIN media_files ON {parent.__tablename__}.image_id = media_files.id"
            in sql
        )
        assert f"WHERE {parent.__tablename__}.id = 42" in sql
        assert f"AND {parent.__tablename__}.owner_id = 3" in sql

    @pytest.mark.parametrize("row", [None, (42, None)])
    async def test_get_cover_for__distinguishes_missing_parent_from_missing_cover(
        self, row: tuple[int, None] | None
    ) -> None:
        session = create_autospec(AsyncSession, instance=True, spec_set=True)
        result = create_autospec(Result, instance=True, spec_set=True)
        result.one_or_none.return_value = row
        session.execute.return_value = result
        repository = FileRepository(session, scope=OwnerScope(3))

        if row is None:
            with pytest.raises(NotFoundError, match="No instance with id 42 found"):
                await repository.get_cover_for(Episode, 42)
        else:
            assert await repository.get_cover_for(Episode, 42) is None

    async def test_first_with_episodes__returns_eager_loaded_file(self) -> None:
        media_file = make_file(id=7)
        session = create_autospec(AsyncSession, instance=True)
        result = MagicMock()
        result.scalar_one_or_none.return_value = media_file
        session.execute.return_value = result

        found = await FileRepository(session).first_with_episodes(7)

        assert found is media_file
        statement = session.execute.await_args.args[0]
        assert statement.compile().params == {"id_1": 7}

    async def test_all_by_path__excludes_ids_and_orders_results(self) -> None:
        files = [make_file(id=8), make_file(id=11)]
        session = create_autospec(AsyncSession, instance=True)
        result = MagicMock()
        result.all.return_value = files
        session.scalars.return_value = result

        found = await FileRepository(session).all_by_path(
            "audio/shared.mp3",
            excluded_ids=(7, 10),
        )

        assert found == files
        statement = session.scalars.await_args.args[0]
        sql = str(statement)
        assert "media_files.path =" in sql
        assert "media_files.id NOT IN" in sql
        assert "ORDER BY media_files.id" in sql

    async def test_all_by_path__does_not_query_empty_paths(self) -> None:
        session = create_autospec(AsyncSession, instance=True)

        found = await FileRepository(session).all_by_path("")

        assert found == []
        session.scalars.assert_not_awaited()
