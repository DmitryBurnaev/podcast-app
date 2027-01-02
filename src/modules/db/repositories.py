"""DB-specific module that provides specific operations on the database."""

import logging
import uuid
from collections.abc import Collection, Mapping
from pathlib import Path
from datetime import UTC, datetime
from typing import (
    Callable,
    Generic,
    TypeVar,
    Any,
    TypedDict,
    Sequence,
    ParamSpec,
    cast,
    Literal,
    NamedTuple,
    ClassVar,
    overload,
    Unpack,
)

from sqlalchemy import (
    select,
    BinaryExpression,
    delete,
    Select,
    update,
    CursorResult,
    func,
    or_,
    Row,
    and_,
    ColumnElement,
)
from sqlalchemy.engine import Result, ScalarResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, raiseload, selectinload
from sqlalchemy.sql.elements import SQLCoreOperations
from sqlalchemy.sql.operators import isnot
from sqlalchemy.sql.roles import ColumnsClauseRole

from src.modules.common.types import OwnerScope, SystemScope
from src.modules.common.constants import SourceType
from src.modules.common.exceptions import NotFoundError
from src.modules.db.models import BaseModel, User, UserSession, File
from src.modules.db.models.media import MediaType
from src.modules.db.models.users import UserAccessToken, UserIP, UserInvite
from src.modules.db.models.podcasts import Cookie, Episode, EpisodeStatus, Podcast
from src.modules.schemas.progress import StreamEpisode

__all__ = (
    "UserRepository",
    "UserSessionRepository",
    "UserInviteRepository",
    "UserIPRepository",
    "UserAccessTokenRepository",
)

from src.modules.schemas.statistics import DashboardEpisode, DashboardPodcast, PodcastStatistics

ModelT = TypeVar("ModelT", bound=BaseModel)
logger = logging.getLogger(__name__)
P = ParamSpec("P")
RT = TypeVar("RT")
type FilterT = int | str | bool | datetime | list[dict] | list[int] | None
type ScopedFilterT = FilterT | dict[str, Any]
type UpdateT = int | str | datetime | None
type GetOrCreateT = int | str | bool | datetime | list[dict] | None
type CreateT = int | str | bool | datetime | dict[str, Any] | list[dict] | list[int] | None
type BaseOrderT = Literal[
    "id", "name", "title", "created_at", "updated_at", "-created_at", "-updated_at"
]
type PodcastOrderT = Literal["id", "name", "created_at", "updated_at", "-created_at", "-updated_at"]
type EpisodeOrderT = Literal[
    "id", "title", "created_at", "updated_at", "-created_at", "-updated_at"
]

type RepositoryScope = OwnerScope | SystemScope


class VendorsFilter(TypedDict):
    """Simple structure to filter users by specific params"""

    ids: list[int] | None
    slug: str | None


class ActiveVendorsStat(TypedDict):
    active: int
    inactive: int


class EpisodesStatData(NamedTuple):
    total_count: int = 0
    total_duration: int = 0
    total_file_size: int = 0
    last_created_at: datetime | None = None
    last_published_at: datetime | None = None


class BaseRepository(Generic[ModelT]):
    """Base repository interface."""

    model: type[ModelT]
    scope_default: ClassVar[SystemScope | None] = None
    scope_field: ClassVar[str | None] = None

    def __init__(
        self,
        session: AsyncSession,
        scope: RepositoryScope | None = None,
    ) -> None:
        self.session: AsyncSession = session
        scope_ = scope or self.scope_default
        if self.scope_field is None and scope_ is None:
            raise ValueError(f"{self.__class__.__name__} does not support ownership scopes")

        elif scope_ is None:
            raise ValueError(
                f"{self.__class__.__name__} requires OwnerScope or explicit SystemScope.ALL"
            )

        self.scope = scope_

    async def get(self, instance_id: int, **filters: FilterT) -> ModelT:
        """Selects instance by provided ID"""
        # TODO: research and encapsulate checking on owner
        instance: ModelT | None = await self.first(**(filters | {"id": instance_id}))
        if not instance:
            raise NotFoundError(f"No instance with id {instance_id} found")

        return instance

    async def first(self, *ids: int, **filters: FilterT) -> ModelT | None:
        """Selects instance by provided ID"""
        if ids:
            filters["id"] = ids[0]
        statement = self._prepare_statement(filters=filters)
        result = await self.session.execute(statement)
        row = result.fetchone()
        if not row:
            return None

        return row[0]

    async def first_for_update(self, **filters: FilterT) -> ModelT | None:
        """Serialize state transitions while retaining the repository owner scope."""
        statement = (
            self._prepare_statement(filters=filters)
            .with_only_columns(self.model.id)
            .with_for_update()
        )
        instance_id = await self.session.scalar(statement)
        return await self.first(id=instance_id) if instance_id is not None else None

    async def get_or_create(self, index_fields: list[str], **instance_data: FilterT) -> ModelT:
        """Finds instance by provided search filters or create the new one"""
        filters: dict[str, FilterT] = {k: v for k, v in instance_data.items() if k in index_fields}
        instance = await self.first(**filters)
        if not instance:
            instance = await self.create(**instance_data)

        return instance

    async def all(self, **filters: FilterT) -> list[ModelT]:
        """Selects instances from DB"""
        statement = self._prepare_statement(filters=filters)
        result = await self.session.execute(statement)
        return [row[0] for row in result.fetchall()]

    async def all_paginated(
        self,
        offset: int = 0,
        limit: int = 10,
        order_by: BaseOrderT = "-created_at",
        **filters: FilterT,
    ) -> tuple[list[ModelT], int]:
        """Get paginated objects with optional filters.

        Args:
            offset: Number of items to skip
            limit: Maximum number of items to return
            order_by: PodcastOrderT
            **filters: Optional filters to apply

        Returns:
            Tuple of (objects list, total count)
        """
        logger.debug("[DB] Getting paginated %s (offset=%i, limit=%i)", self.model, offset, limit)
        statement = self._prepare_statement(filters=filters)
        oder_by_criteria = self._sort_criteria(order_by)
        objects = await self.session.scalars(
            statement.order_by(oder_by_criteria).offset(offset).limit(limit)
        )
        total: int = await self.get_total_count(**filters)
        instances: list[ModelT] = list(objects.all())
        logger.debug("[DB] Found %i instances, total: %i", len(instances), total)
        return instances, total

    async def create(self, **value: CreateT) -> ModelT:
        """Creates new instance"""
        scoped_value = self._apply_scope_filters(value)
        logger.debug("[DB] Creating [%s]: %s", self.model.__name__, scoped_value)
        instance = self.model(**scoped_value)
        self.session.add(instance)
        return instance

    async def update(self, instance: ModelT, **value: UpdateT) -> None:
        """Just updates the instance with provided update_value."""
        self._assert_instance_scope(instance)
        for key, field_value in value.items():
            setattr(instance, key, field_value)

        self.session.add(instance)

    async def delete(self, instance: ModelT) -> None:
        """Remove the instance from the DB."""
        self._assert_instance_scope(instance)
        await self.session.delete(instance)

    async def delete_by_ids(self, removing_ids: Sequence[int]) -> None:
        """Remove the instances from the DB."""
        statement = delete(self.model).filter(self.model.id.in_(removing_ids))
        statement = self._apply_scope_statement(statement)
        await self.session.execute(statement)

    async def update_by_ids(self, updating_ids: Sequence[int], value: dict[str, Any]) -> None:
        """Update the instances by their IDs"""
        by_owners_filter = self._scope_filters()
        by_owners_filter_msg = (
            f" | for owner #{by_owners_filter['owner_id']}" if by_owners_filter else ""
        )
        logger.info(
            "[DB] Updating %i instances: %r%s",
            len(updating_ids),
            updating_ids,
            by_owners_filter_msg,
        )

        statement = update(self.model).filter(self.model.id.in_(updating_ids))
        statement = self._apply_scope_statement(statement)

        result: CursorResult[Any] = cast(
            CursorResult[Any], await self.session.execute(statement, value)
        )
        await self.session.flush()
        logger.info("[DB] Updated %i instances", result.rowcount)

    async def update_by_filters(self, filters: dict[str, FilterT], value: dict[str, Any]) -> None:
        """Update the instances by some filters"""
        scoped_filters = self._apply_scope_filters(filters)
        logger.info("[DB] Updating instances by filter: %s", scoped_filters)

        statement = update(self.model).filter_by(**scoped_filters)
        result: CursorResult[Any] = cast(
            CursorResult[Any], await self.session.execute(statement, value)
        )
        await self.session.flush()
        logger.info("[DB] Updated %i instances", result.rowcount)

    async def get_total_count(self, **filters: FilterT) -> int:
        """Get total count of instances by filters."""
        logger.debug("[DB] Getting total count of %s: %s", self.model.__name__, filters)
        statement = self._prepare_statement(filters=filters, entities=[func.count(self.model.id)])
        return await self.session.scalar(statement) or 0

    @overload
    def _prepare_statement(
        self, filters: dict[str, FilterT], entities: None = None
    ) -> Select[ModelT]: ...

    @overload
    def _prepare_statement(
        self,
        filters: dict[str, FilterT],
        entities: list[ColumnsClauseRole | SQLCoreOperations[Any]],
    ) -> Select[Unpack[tuple[Any, ...]]]: ...

    def _prepare_statement(
        self,
        filters: dict[str, FilterT],
        entities: list[ColumnsClauseRole | SQLCoreOperations[Any]] | None = None,
    ) -> Select:

        scoped_filters = self._apply_scope_filters(filters)
        filters_stmts: list[BinaryExpression[bool]] = []
        if (ids := scoped_filters.pop("ids", None)) and isinstance(ids, list):
            filters_stmts.append(self.model.id.in_(ids))

        statement = (
            select(*entities).select_from(self.model)
            if entities is not None
            else select(self.model)
        )
        # Aggregate entities can expose the same column name on multiple tables.
        filters_stmts.extend(
            getattr(self.model, field_name) == value for field_name, value in scoped_filters.items()
        )
        if filters_stmts:
            statement = statement.filter(*filters_stmts)

        return statement

    def _filter_criteria(self, filter_kwargs) -> ColumnElement[bool]:
        filters: list[BinaryExpression[bool]] = []
        for filter_name, filter_value in filter_kwargs.items():
            field_name, _, criteria = filter_name.partition("__")
            field = getattr(self.model, field_name)
            if criteria in ("eq", ""):
                filters.append(field == filter_value)
            elif criteria == "gt":
                filters.append(field > filter_value)
            elif criteria == "lt":
                filters.append(field < filter_value)
            elif criteria == "is":
                filters.append(field.is_(filter_value))
            elif criteria == "in":
                filters.append(field.in_(filter_value))
            elif criteria == "inarr":
                filters.append(field.contains([filter_value]))
            elif criteria == "icontains":
                filters.append(field.ilike(f"%{filter_value}%"))
            elif criteria == "ne":
                filters.append(field != filter_value)
            else:
                raise NotImplementedError(f"Unexpected criteria: {criteria}")

        return and_(True, *filters)

    def _sort_criteria(self, sort_by: str) -> Callable[[], BinaryExpression[bool]]:
        field_name: str = sort_by.removeprefix("-")
        field = getattr(self.model, field_name)
        return field.desc() if sort_by.startswith("-") else field.asc()

    def _scope_filters(self) -> dict[str, int]:
        if not isinstance(self.scope, OwnerScope):
            return {}
        if self.scope_field is None:
            raise ValueError(f"{self.__class__.__name__} cannot apply an ownership scope")
        return {self.scope_field: self.scope.user_id}

    def _apply_scope_filters(
        self, filters: Mapping[str, ScopedFilterT]
    ) -> dict[str, ScopedFilterT]:
        scoped_filters = dict(filters)
        scope_filters = self._scope_filters()
        for field_name, owner_id in scope_filters.items():
            existing = scoped_filters.get(field_name)
            if existing is not None and existing != owner_id:
                raise ValueError(f"Conflicting {field_name} for {self.__class__.__name__}")
            scoped_filters[field_name] = owner_id
        return scoped_filters

    def _apply_scope_statement(self, statement: Any) -> Any:
        scope_filters = self._scope_filters()
        return statement.filter_by(**scope_filters) if scope_filters else statement

    def _assert_instance_scope(self, instance: ModelT) -> None:
        if not isinstance(self.scope, OwnerScope):
            return
        if self.scope_field is None or getattr(instance, self.scope_field) != self.scope.user_id:
            raise ValueError(f"{self.__class__.__name__} instance is outside the active scope")


class DatabaseHealthRepository(BaseRepository[User]):
    """Check whether the application's database connection can execute a query."""

    model = User
    scope_default = SystemScope.ALL

    async def ping(self) -> None:
        """Execute a minimal query on the configured database session."""
        await self.session.execute(select(1))


class UserRepository(BaseRepository[User]):
    """User's repository."""

    model = User
    scope_default = SystemScope.ALL

    async def get_by_email(self, email: str) -> User | None:
        """Get user by email (login)."""
        logger.debug("[DB] Getting user by email: %s", email)
        users = await self.all(email=email)
        if not users:
            return None
        return users[0]


class UserSessionRepository(BaseRepository[UserSession]):
    """Browser session rows (public_id in cookie)."""

    model = UserSession
    scope_field = "user_id"
    scope_default = SystemScope.ALL

    async def get_active_with_user(self, public_id: str) -> tuple[UserSession, User] | None:
        """Return session and user if cookie id is valid and not expired."""
        now = datetime.now(UTC)
        stmt = (
            select(UserSession, User)
            .join(User, UserSession.user_id == User.id)
            .where(
                UserSession.public_id == public_id,
                UserSession.is_active.is_(True),
                UserSession.expired_at > now,
            )
            .limit(1)
        )
        stmt = self._apply_scope_statement(stmt)
        result = await self.session.execute(stmt)
        row = result.first()
        if not row:
            return None
        return row[0], row[1]

    async def deactivate_by_public_id(self, public_id: str) -> None:
        """Invalidate session on logout (idempotent)."""
        user_session = await self.first(public_id=public_id)
        if user_session is None:
            return

        await self.update(user_session, is_active=False)

    async def deactivate_for_user(self, user_id: int) -> None:
        """Invalidate every API and browser session for a user."""
        await self.update_by_filters(filters={"user_id": user_id}, value={"is_active": False})


class UserInviteRepository(BaseRepository[UserInvite]):
    """User invitation repository."""

    model = UserInvite
    scope_field = "owner_id"
    scope_default = SystemScope.ALL

    async def get_valid(self, token: str, email: str) -> UserInvite | None:
        """Return an unused, unexpired invitation matching an email."""
        statement = select(UserInvite).where(
            UserInvite.token == token,
            UserInvite.email == email,
            UserInvite.is_applied.is_(False),
            UserInvite.expired_at > datetime.now(UTC),
        )
        statement = self._apply_scope_statement(statement)
        return await self.session.scalar(statement)


class UserIPRepository(BaseRepository[UserIP]):
    """Registered user-address repository."""

    model = UserIP
    scope_field = "user_id"

    async def history_page(
        self, limit: int, before: datetime | None = None, before_id: int | None = None
    ) -> list[UserIP]:
        """Return addresses ordered by creation time and ID, starting before a cursor."""
        statement = (
            self._prepare_statement(filters={})
            .order_by(UserIP.created_at.desc(), UserIP.id.desc())
            .limit(limit)
        )
        if before is not None and before_id is not None:
            statement = statement.where(
                or_(
                    UserIP.created_at < before,
                    and_(UserIP.created_at == before, UserIP.id < before_id),
                )
            )
        return list((await self.session.scalars(statement)).all())


class PodcastRepository(BaseRepository[Podcast]):
    """Podcast's repository."""

    model = Podcast
    scope_field = "owner_id"

    async def notification_titles(self, ids: set[int]) -> dict[int, str]:
        """Resolve current podcast titles within the repository's ownership scope."""
        if not ids:
            return {}

        statement = select(Podcast.id, Podcast.name).where(Podcast.id.in_(ids))
        rows = await self.session.execute(self._apply_scope_statement(statement))
        return {resource_id: title for resource_id, title in rows}

    async def dashboard_cards(self, limit: int) -> list[DashboardPodcast]:
        """Read the fields displayed on the dashboard in podcast ID order."""
        statement = (
            select(Podcast.id, Podcast.name, Podcast.description, Podcast.image_id)
            .order_by(Podcast.id)
            .limit(limit)
        )
        if isinstance(self.scope, OwnerScope):
            statement = statement.where(Podcast.owner_id == self.scope.user_id)

        rows = await self.session.execute(statement)
        return [
            DashboardPodcast(id=podcast_id, name=name, description=description, image_id=image_id)
            for podcast_id, name, description, image_id in rows
        ]

    async def all_with_aggregations(
        self,
        offset: int = 0,
        limit: int = 10,
        order_by: PodcastOrderT = "id",
        **filters: FilterT,
    ) -> tuple[list[Podcast], int]:
        """Get podcasts with aggregated episode statistics (count, duration, size, dates).

        Adds dynamic attributes to Podcast objects:
        - episodes_count: int
        - duration: int (total seconds)
        - total_file_size: int (total bytes)
        - last_publication_date: datetime | None
        - last_download_date: datetime | None
        """
        logger.debug("[DB] Getting podcasts with aggregations: %s", filters)
        filters_dict = self._apply_scope_filters(filters)

        # Select page IDs before joining episode/file rows. Applying OFFSET/LIMIT
        # to a grouped aggregate query produced empty non-first pages on PostgreSQL.
        filters_stmts: list[BinaryExpression[bool]] = []
        if (ids := filters_dict.pop("ids", None)) and isinstance(ids, list):
            filters_stmts.append(Podcast.id.in_(ids))

        page_statement = select(Podcast.id).filter_by(**filters_dict)
        if filters_stmts:
            page_statement = page_statement.filter(*filters_stmts)
        page = (
            page_statement.order_by(self._sort_criteria(order_by))
            .offset(offset)
            .limit(limit)
            .subquery()
        )

        # Build aggregation query with LEFT JOINs to include podcasts without episodes.
        statement = (
            select(
                Podcast,
                func.count(Episode.id).label("episodes_count"),
                func.coalesce(func.sum(Episode.length), 0).label("total_duration"),
                func.coalesce(func.sum(File.size), 0).label("total_size"),
                func.max(Episode.published_at).label("last_published_at"),
                func.max(Episode.created_at).label("last_created_at"),
            )
            .join(page, Podcast.id == page.c.id)
            .outerjoin(Episode, Podcast.id == Episode.podcast_id)
            .outerjoin(File, Episode.audio_id == File.id)
            .group_by(Podcast.id)
            .order_by(self._sort_criteria(order_by))
        )

        result = await self.session.execute(statement)
        rows = result.all()
        podcasts_with_stats = []
        for row in rows:
            podcast: Podcast = row[0]
            podcast.stat = PodcastStatistics(
                episodes_count=row.episodes_count,
                total_duration=row.total_duration,
                total_size=row.total_size,
                last_published_at=row.last_published_at,
                last_created_at=row.last_created_at,
            )
            podcasts_with_stats.append(podcast)

        total = await self.get_total_count(**filters)
        logger.debug(
            "[DB] Found %i podcasts with aggregations, total: %i",
            len(podcasts_with_stats),
            total,
        )
        return podcasts_with_stats, total

    async def get_first_with_aggregations(self, **filters: FilterT) -> Podcast | None:
        """Return the first podcast with aggregation fields populated."""
        logger.info("[DB] Getting 1st instance by filter: %s", filters)
        instances, _ = await self.all_with_aggregations(
            limit=1,
            order_by="id",
            **cast(Any, filters),
        )
        if not instances:
            return None

        if len(instances) > 1:
            logger.warning("[DB] Found %i instances (expected 1) with aggregations", len(instances))

        return instances[0]

    async def update_by_filters(self, filters: dict[str, FilterT], value: dict[str, Any]) -> None:
        """Update the instances by some filters"""
        scoped_filters = self._apply_scope_filters(filters)
        logger.info("[DB] Updating instances by filter: %s", scoped_filters)
        statement = update(self.model).filter(self._filter_criteria(scoped_filters))
        result: CursorResult[Any] = cast(
            CursorResult[Any], await self.session.execute(statement, value)
        )
        await self.session.flush()
        logger.info("[DB] Updated %i instances", result.rowcount)


class EpisodeRepository(BaseRepository[Episode]):
    """Podcast's repository."""

    model = Episode
    scope_field = "owner_id"

    async def notification_titles(self, ids: set[int]) -> dict[int, str]:
        """Resolve current episode titles within the repository's ownership scope."""
        if not ids:
            return {}

        statement = select(Episode.id, Episode.title).where(Episode.id.in_(ids))
        rows = await self.session.execute(self._apply_scope_statement(statement))
        return {resource_id: title for resource_id, title in rows}

    async def update_progress_status(
        self,
        filters: dict[str, FilterT],
        *,
        status: EpisodeStatus,
        published_at: datetime | None = None,
    ) -> set[tuple[int, int]]:
        """Update worker state and capture the IDs to publish after commit."""
        values: dict[str, EpisodeStatus | datetime] = {"status": status}
        if published_at is not None:
            values["published_at"] = published_at

        statement = (
            update(Episode)
            .where(self._filter_criteria(self._apply_scope_filters(filters)))
            .values(**values)
            .returning(Episode.owner_id, Episode.id)
        )
        result = await self.session.execute(statement)
        return {(owner_id, episode_id) for owner_id, episode_id in result}

    async def recent_for_dashboard(self, limit: int) -> list[DashboardEpisode]:
        """Read recent cards without instantiating episodes or loading their relations."""
        statement = (
            select(
                Episode.id,
                Episode.title,
                Episode.status,
                Episode.created_at,
                Podcast.name,
                Episode.image_id,
            )
            .select_from(Episode)
            .join(Podcast, Episode.podcast_id == Podcast.id)
            .where(Podcast.owner_id == Episode.owner_id)
            .order_by(Episode.created_at.desc(), Episode.id.desc())
            .limit(limit)
        )
        if isinstance(self.scope, OwnerScope):
            statement = statement.where(Episode.owner_id == self.scope.user_id)

        rows = await self.session.execute(statement)
        return [
            DashboardEpisode(
                id=episode_id,
                title=title,
                status=status,
                created_at=created_at,
                podcast_name=podcast_name,
                in_progress=status in Episode.PROGRESS_STATUSES,
                image_id=image_id,
            )
            for episode_id, title, status, created_at, podcast_name, image_id in rows
        ]

    async def all_in_progress(self) -> list[Episode]:
        """Return current owner's episodes that are being processed."""
        statement = select(self.model).where(self.model.status.in_(self.model.PROGRESS_STATUSES))
        statement = self._apply_scope_statement(statement)

        result: ScalarResult[Episode] = await self.session.scalars(statement)
        return list(result.all())

    async def stream_episodes(
        self, episode_ids: Collection[int], *, include_active: bool
    ) -> list[StreamEpisode]:
        """Load only the fields needed to maintain an owned progress stream."""
        requested: ColumnElement[bool] = Episode.id.in_(episode_ids)
        if include_active:
            requested = or_(requested, Episode.status.in_(Episode.PROGRESS_STATUSES))

        statement = (
            select(Episode.id, Episode.status, Episode.source_id, File.path)
            .select_from(Episode)
            .outerjoin(File, File.id == Episode.audio_id)
            .where(requested)
            .order_by(Episode.id)
        )
        if isinstance(self.scope, OwnerScope):
            statement = statement.where(Episode.owner_id == self.scope.user_id)

        rows = await self.session.execute(statement)
        return [
            StreamEpisode(
                id=episode_id,
                status=status,
                download_key=(
                    Episode.audio_filename_for(source_id, path).partition(".")[0]
                    if status in Episode.PROGRESS_STATUSES
                    else None
                ),
            )
            for episode_id, status, source_id, path in rows
        ]

    async def count_by_status(self) -> dict[EpisodeStatus, int]:
        """Return episode totals for every status, including statuses with no rows."""
        statement = select(Episode.status, func.count(Episode.id)).group_by(Episode.status)
        statement = self._apply_scope_statement(statement)
        result: Result[EpisodeStatus, int] = await self.session.execute(statement)
        counts = {status: 0 for status in EpisodeStatus}
        for status, count in result.tuples():
            counts[status] = count
        return counts

    async def safe_delete(self, episode: Episode) -> None:
        """Delete an episode row and unreferenced linked file rows without touching S3."""
        self._assert_instance_scope(episode)
        if episode.status in Episode.PROGRESS_STATUSES:
            raise ValueError("Episode in progress cannot be deleted")

        file_ids = [file_id for file_id in (episode.audio_id, episode.image_id) if file_id]
        await self.session.delete(episode)
        await self.session.flush()

        for file_id in file_ids:
            is_used = await self.session.scalar(
                select(func.count(Episode.id)).filter(
                    or_(Episode.audio_id == file_id, Episode.image_id == file_id)
                )
            )
            if is_used:
                continue

            file = await FileRepository(self.session, scope=self.scope).first(id=file_id)
            if file is None:
                continue

            if not file.path:
                logger.warning(
                    "[DB] Attached to episode %s file instance %s doesn't have path", episode, file
                )
                continue

            path = Path(str(file.path))
            if path.is_absolute() and path.exists() and path.is_file():
                path.unlink(missing_ok=True)

            await self.session.delete(file)

    def _filtered_statement(self, filters: dict[str, FilterT]) -> Select[Episode]:
        """Apply the same episode filters to listing and pagination."""
        scoped_filters = self._apply_scope_filters(filters)
        logger.debug("[DB] Getting all episodes: %s", scoped_filters)
        statement = select(self.model).outerjoin(File, Episode.audio_id == File.id)

        def _process_suffix(statement: Select, field_name: str, suffix: str, value: Any) -> Select:
            field = getattr(self.model, field_name)
            match suffix:
                case "ne":
                    statement = statement.filter(field != value)
                case "gt":
                    statement = statement.filter(field > value)
                case "lt":
                    statement = statement.filter(field < value)
                case "lte":
                    statement = statement.filter(field <= value)
                case "gte":
                    statement = statement.filter(field >= value)
                case "isnot":
                    if not (isinstance(value, bool) or value is None):
                        raise TypeError("Filter statement can take only boolean / None values")

                    statement = statement.filter(isnot(field, value))
                case _:
                    logger.warning(
                        "[DB] Unknown filter suffix '%s' | field: '%s'",
                        suffix,
                        field_name,
                    )

            return statement

        for filter_key, filter_value in scoped_filters.items():
            match filter_key:
                case "search":
                    statement = statement.filter(
                        or_(
                            Episode.title.ilike(f"%{filter_value}%"),
                            Episode.description.ilike(f"%{filter_value}%"),
                        )
                    )

                case "podcast_id":
                    statement = statement.filter(Episode.podcast_id == filter_value)

                case "statuses":
                    statuses_str = str(filter_value)
                    statuses: list[str] = [st.upper() for st in statuses_str.split(",")]
                    statement = statement.filter(Episode.status.in_(statuses))

                case "audio__size__gte":
                    if not isinstance(filter_value, int):
                        raise ValueError("Invalid value for 'audio__size__gte'")

                    statement = statement.filter(File.size >= int(filter_value))

                case "audio__size__lte":
                    if not isinstance(filter_value, int):
                        raise ValueError("Invalid value for 'audio__size__lte'")

                    statement = statement.filter(File.size <= int(filter_value))

                case "podcast__name":
                    statement = statement.join(Podcast, Episode.podcast_id == Podcast.id).filter(
                        Podcast.name.ilike(f"%{filter_value}%")
                    )

                case _:
                    field_name, _, suffix = filter_key.partition("__")
                    if suffix:
                        statement = _process_suffix(
                            statement=statement,
                            field_name=field_name,
                            suffix=suffix,
                            value=filter_value,
                        )
                    else:
                        statement = statement.filter(getattr(Episode, field_name) == filter_value)

        return statement

    async def all(self, **filters: FilterT) -> list[Episode]:
        statement = self._filtered_statement(filters).order_by(Episode.created_at.desc())
        return list((await self.session.scalars(statement)).all())

    async def all_paginated(
        self,
        offset: int = 0,
        limit: int = 10,
        order_by: BaseOrderT = "-created_at",
        **filters: FilterT,
    ) -> tuple[list[Episode], int]:
        statement = self._filtered_statement(filters)
        total = (
            await self.session.scalar(select(func.count()).select_from(statement.subquery())) or 0
        )
        episodes = await self.session.scalars(
            statement.order_by(self._sort_criteria(order_by)).offset(offset).limit(limit)
        )
        return list(episodes.all()), total

    async def update_by_filters(self, filters: dict[str, FilterT], value: dict[str, Any]) -> None:
        """Update the instances by some filters"""
        scoped_filters = self._apply_scope_filters(filters)
        logger.info("[DB] Updating instances by filter: %s", scoped_filters)
        statement = update(self.model).filter(self._filter_criteria(scoped_filters))
        result: CursorResult[Any] = cast(
            CursorResult[Any], await self.session.execute(statement, value)
        )
        await self.session.flush()
        logger.info("[DB] Updated %i instances", result.rowcount)

    #
    # async def _prepare_filters(self, **filters: FilterT) -> list[Statement]:
    #     """Get all episodes, but with extended filters' logic."""
    #     logger.debug("[DB] Getting filters for episodes: %s", filters)
    #
    #     def process_suffix(field_name: str, suffix: str, value: Any) -> Any:
    #         field = getattr(self.model, field_name)
    #         match suffix:
    #             case "ne":
    #                 statement = statement.filter(field != value)
    #             case "gt":
    #                 statement = statement.filter(field > value)
    #             case "lt":
    #                 statement = statement.filter(field < value)
    #             case "lte":
    #                 statement = statement.filter(field <= value)
    #             case "gte":
    #                 statement = statement.filter(field >= value)
    #             case "isnot":
    #                 statement = statement.filter(isnot(field, value))
    #             case _:
    #                 logger.warning(
    #                     "[DB] Unknown filter suffix '%s' | field: '%s'", suffix, field_name
    #                 )
    #                 statement = statement
    #
    #         return statement
    #
    #     for filter_key, filter_value in filters.items():
    #         match filter_key:
    #             case "search":
    #                 statement = statement.filter(
    #                     or_(
    #                         Episode.title.ilike(f"%{filter_value}%"),
    #                         Episode.description.ilike(f"%{filter_value}%"),
    #                     )
    #                 )
    #
    #             case "podcast_id":
    #                 statement = statement.filter(Episode.podcast_id == filter_value)
    #
    #             case "statuses":
    #                 statuses_str = str(filter_value)
    #                 statuses: list[str] = [st.upper() for st in statuses_str.split(",")]
    #                 statement = statement.filter(Episode.status.in_(statuses))
    #
    #             case "audio__size__gte":
    #                 if not isinstance(filter_value, int):
    #                     raise ValueError("Invalid value for 'audio__size__gte'")
    #
    #                 statement = statement.filter(File.size >= int(filter_value))
    #
    #             case "audio__size__lte":
    #                 if not isinstance(filter_value, int):
    #                     raise ValueError("Invalid value for 'audio__size__lte'")
    #
    #                 statement = statement.filter(File.size <= int(filter_value))
    #
    #             case "podcast__name":
    #                 statement = statement.join(Podcast, Episode.podcast_id == Podcast.id).filter(
    #                     Podcast.name.ilike(f"%{filter_value}%")
    #                 )
    #
    #             case _:
    #                 field_name, _, suffix = filter_key.partition("__")
    #                 if suffix:
    #                     statement = process_suffix(
    #                         statement=statement,
    #                         field_name=field_name,
    #                         suffix=suffix,
    #                         value=filter_value,
    #                     )
    #                 else:
    #                     statement = statement.filter(getattr(Episode, field_name) == filter_value)
    #
    #     result = await self.session.execute(statement.order_by(Episode.created_at.desc()))
    #     return [row[0] for row in result.fetchall()]

    async def get_last(
        self,
        podcast_id: int,
        field: Literal["created_at", "published_at"],
    ) -> Episode | None:
        """Return the latest episode for a podcast ordered by a datetime field."""
        order_by = getattr(Episode, field)
        statement = self._prepare_statement(filters={"podcast_id": podcast_id}).order_by(
            order_by.desc()
        )
        result = await self.session.execute(statement)
        row = result.fetchone()
        return row[0] if row else None

    async def get_aggregated(self, podcast_id: int | None = None) -> EpisodesStatData:
        """Get aggregated stats for episodes, optionally filtered by podcast_id."""
        filters: dict[str, FilterT] = {}
        if podcast_id:
            filters["podcast_id"] = podcast_id

        statement = self._prepare_statement(
            filters=filters,
            entities=[
                func.max(Episode.created_at).label("last_created_at"),
                func.max(Episode.published_at).label("last_published_at"),
                func.count(Episode.id).label("total_count"),
                func.coalesce(func.sum(Episode.length), 0).label("total_duration"),
                func.coalesce(func.sum(File.size), 0).label("total_size"),
            ],
        ).outerjoin(File, Episode.audio_id == File.id)

        result = await self.session.execute(statement)
        row_data: Row | None = result.fetchone()
        if not row_data:
            return EpisodesStatData()

        return EpisodesStatData(
            total_count=row_data.total_count,
            total_duration=row_data.total_duration,
            total_file_size=row_data.total_size,
            last_created_at=row_data.last_created_at,
            last_published_at=row_data.last_published_at,
        )


class CookieRepository(BaseRepository[Cookie]):
    """
    Cookie Repository class
    """

    model = Cookie
    scope_field = "owner_id"

    async def latest_for_source(self, source_type: SourceType) -> Cookie | None:
        """Return the most recently created cookie for this scope and source."""
        statement = (
            self._prepare_statement(filters={"source_type": source_type})
            .order_by(Cookie.created_at.desc(), Cookie.id.desc())
            .limit(1)
        )
        return await self.session.scalar(statement)


class FileRepository(BaseRepository[File]):
    """
    File Repository class
    """

    model = File
    scope_field = "owner_id"
    scope_default = SystemScope.ALL

    async def audio_owner_ids_for_source(self, source_url: str) -> set[int]:
        """Find owners whose episode totals use the source's audio rows."""
        statement = (
            select(Episode.owner_id)
            .join(File, Episode.audio_id == File.id)
            .where(File.source_url == source_url)
            .distinct()
        )
        return set(await self.session.scalars(statement))

    async def dashboard_owner_ids_for_file(self, file_id: int) -> set[int]:
        """Find owners whose summary refers to this audio or podcast cover."""
        statement = (
            select(Episode.owner_id)
            .where(Episode.audio_id == file_id)
            .union(select(Podcast.owner_id).where(Podcast.image_id == file_id))
        )
        return set(await self.session.scalars(statement))

    async def get_cover_for(
        self, parent: type[Episode] | type[Podcast], parent_id: int, session_id: str
    ) -> File | None:
        """Check the active session and object owner while selecting cover metadata."""
        if not isinstance(self.scope, OwnerScope):
            raise ValueError("FileRepository.get_cover_for() requires OwnerScope")

        statement = (
            select(File)
            .select_from(parent)
            .join(File, parent.image_id == File.id)
            .join(User, User.id == parent.owner_id)
            .join(UserSession, UserSession.user_id == User.id)
            .where(
                parent.id == parent_id,
                parent.owner_id == self.scope.user_id,
                User.is_active.is_(True),
                UserSession.public_id == session_id,
                UserSession.is_active.is_(True),
                UserSession.expired_at > func.now(),
                File.type == MediaType.IMAGE,
                or_(
                    and_(File.public.is_(True), File.source_url != ""),
                    and_(File.available.is_(True), File.path != ""),
                ),
            )
            .options(
                load_only(
                    File.type, File.path, File.source_url, File.public, File.hash, raiseload=True
                ),
                raiseload("*"),
            )
        )
        return (await self.session.execute(statement)).scalar_one_or_none()

    async def get_total_size(self) -> int:
        """Return the total size of all file rows in bytes."""
        statement = select(func.coalesce(func.sum(File.size), 0))
        statement = self._apply_scope_statement(statement)
        total_size = await self.session.scalar(statement)
        return int(total_size or 0)

    async def all_by_ids_with_episode_references(
        self,
        file_ids: Collection[int],
    ) -> list[File]:
        """Load selected files together with every episode that references them."""
        normalized_ids = tuple(dict.fromkeys(file_ids))
        if not normalized_ids:
            return []

        statement = (
            select(File)
            .where(File.id.in_(normalized_ids))
            .options(
                selectinload(File.audio_episodes),
                selectinload(File.image_episodes),
            )
            .order_by(File.id)
        )
        statement = self._apply_scope_statement(statement)
        result: ScalarResult[File] = await self.session.scalars(statement)
        return list(result.unique().all())

    async def find_path_references(
        self,
        paths: Collection[str],
        *,
        excluded_ids: Collection[int] = (),
    ) -> dict[str, tuple[int, ...]]:
        """Return file IDs outside ``excluded_ids`` that reuse one of the given paths."""
        normalized_paths = tuple(dict.fromkeys(path for path in paths if path))
        if not normalized_paths:
            return {}

        statement = select(File.id, File.path).where(File.path.in_(normalized_paths))
        statement = self._apply_scope_statement(statement)
        if excluded_ids:
            statement = statement.where(File.id.not_in(excluded_ids))

        result: Result[int, str] = await self.session.execute(
            statement.order_by(File.path, File.id)
        )
        references: dict[str, list[int]] = {}
        for file_id, path in result.tuples():
            references.setdefault(path, []).append(file_id)
        return {path: tuple(file_ids) for path, file_ids in references.items()}

    async def first_with_episodes(self, file_id: int) -> File | None:
        """Load a file and the episodes that reference it."""
        statement = (
            select(File)
            .where(File.id == file_id)
            .options(
                selectinload(File.audio_episodes),
                selectinload(File.image_episodes),
            )
        )
        statement = self._apply_scope_statement(statement)
        result = await self.session.execute(statement)
        return result.scalar_one_or_none()

    async def all_by_path(
        self,
        path: str,
        *,
        excluded_ids: Sequence[int] = (),
    ) -> list[File]:
        """Return files that reference one non-empty S3 object path."""
        if not path:
            return []

        statement = select(File).where(File.path == path)
        statement = self._apply_scope_statement(statement)
        if excluded_ids:
            statement = statement.where(File.id.not_in(excluded_ids))

        result = await self.session.scalars(statement.order_by(File.id))
        return list(result.all())

    async def first_by_access_token(self, access_token: str) -> File | None:
        """Lookup media file by public URL token (/m/{token}/, /r/{token}/)."""
        statement = select(File).filter_by(access_token=access_token)
        statement = self._apply_scope_statement(statement)
        result = await self.session.execute(statement)
        row = result.first()
        return row[0] if row else None

    async def copy(self, file_id: int, available: bool = True) -> File:
        """Create a file row copied inside the active owner scope."""
        if not isinstance(self.scope, OwnerScope):
            raise ValueError("FileRepository.copy() requires OwnerScope")

        source_file: File = await self.get(file_id)
        logger.debug("Copying file: source %s | owner_id %s", source_file, self.scope.user_id)
        return await self.create(
            type=source_file.type,
            available=available,
            path=source_file.path,
            size=source_file.size,
            source_url=source_file.source_url,
            access_token=uuid.uuid4().hex,
        )


class AuthUserSessionRepository(BaseRepository[UserSession]):
    """Auth user session repository."""

    model = UserSession
    scope_field = "user_id"
    scope_default = SystemScope.ALL

    async def get_active(self, user_id: int) -> UserSession | None:
        """Get active user session."""
        return await self.first(user_id=user_id, is_active=True)

    async def get_active_by_public_id(self, public_id: str) -> UserSession | None:
        """Get active user session by public ID."""
        return await self.first(public_id=public_id, is_active=True)


class UserAccessTokenRepository(BaseRepository[UserAccessToken]):
    """User access token repository."""

    model = UserAccessToken
    scope_field = "user_id"

    async def get_active(self, user_id: int) -> UserAccessToken | None:
        """Get active user access token."""
        statement = self._prepare_statement(filters={"user_id": user_id, "enabled": True}).where(
            UserAccessToken.expires_in > datetime.now(UTC)
        )
        return await self.session.scalar(statement)

    async def get_active_by_token(self, token: str) -> UserAccessToken | None:
        """Get active user access token by token."""
        statement = self._prepare_statement(filters={"token": token, "enabled": True}).where(
            UserAccessToken.expires_in > datetime.now(UTC)
        )
        return await self.session.scalar(statement)
