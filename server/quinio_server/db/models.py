from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class ReadingActivity(Base):
    __tablename__ = "reading_activity"

    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    book_key: Mapped[str] = mapped_column(String(256))
    title: Mapped[str] = mapped_column(String(1024))
    started_at: Mapped[int] = mapped_column(BigInteger)
    utc_offset_seconds: Mapped[int]
    active_seconds: Mapped[int]
    words: Mapped[int | None] = mapped_column(BigInteger)


class ReadingActivityReset(Base):
    __tablename__ = "reading_activity_resets"

    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    cleared_before: Mapped[int] = mapped_column(BigInteger)


class HighlightSyncState(Base):
    __tablename__ = "highlight_sync_state"

    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)


class Highlight(Base):
    """Private annotations survive removal of the downloaded document."""

    __tablename__ = "highlights"
    __table_args__ = (Index("ix_highlights_user_revision", "user_id", "revision", unique=True),)

    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    metadata_id: Mapped[str | None] = mapped_column(String, nullable=True)
    content_hash: Mapped[str] = mapped_column(String, nullable=False)
    identity_hash_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    locator: Mapped[str] = mapped_column(String, nullable=False)
    text: Mapped[str] = mapped_column(String, nullable=False)
    comment: Mapped[str | None] = mapped_column(String, nullable=True)
    colour: Mapped[str] = mapped_column(String, nullable=False)
    book_title: Mapped[str] = mapped_column(String, nullable=False)
    book_author: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    deleted_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False)


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("user_id", "metadata_id", name="uq_documents_user_metadata"),
        UniqueConstraint("user_id", "content_hash", name="uq_documents_user_content_hash"),
        CheckConstraint(
            "identity_hash_version >= 1",
            name="ck_documents_identity_hash_version_ge_1",
        ),
        Index("ix_documents_user", "user_id"),
    )

    pk: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String, nullable=False)
    metadata_id: Mapped[str | None] = mapped_column(String, nullable=True)
    content_hash: Mapped[str] = mapped_column(String, nullable=False)
    # Phase 0, task F-1 (one-way-door per 2026-05-22 monetization spec):
    # version of the identity-hash algorithm used to derive `content_hash`.
    # Persisted with every record so a future hash-function change does not
    # break sync/cache/recs/export/deletion across millions of rows. Always
    # >= 1; current rows backfill to 1 in migration `progress_003`. Clients
    # reading vN rows recompute on next sync when their algorithm > N.
    identity_hash_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1"), default=1
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    progress: Mapped["Progress | None"] = relationship(
        back_populates="document", uselist=False, cascade="all, delete-orphan"
    )


class Progress(Base):
    __tablename__ = "progress"
    __table_args__ = (
        CheckConstraint("percent >= 0 AND percent <= 1", name="ck_progress_percent_range"),
        # Terminal-state invariant (coordinator §3.10): a row can be
        # in-progress, finished, OR abandoned — never simultaneously
        # finished AND abandoned. The sync write path enforces "clear the
        # other" on terminal-state flips, and the pull path defensively
        # drops `abandoned_at` (finished wins) for legacy rows that
        # pre-date this constraint.
        CheckConstraint(
            "finished_at IS NULL OR abandoned_at IS NULL",
            name="ck_progress_abandoned_xor_finished",
        ),
        Index("ix_progress_document_client_updated_at", "document_pk", "client_updated_at"),
    )

    document_pk: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("documents.pk", ondelete="CASCADE"), primary_key=True
    )
    locator: Mapped[str] = mapped_column(String, nullable=False)
    percent: Mapped[float] = mapped_column(Float, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # pr-α (Bundle 3) / coordinator §3.10. Mutually exclusive with
    # `finished_at` (enforced by `ck_progress_abandoned_xor_finished`).
    # `percent` is intentionally preserved on the abandon transition so
    # "abandoned at 60% should remember 60%".
    abandoned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    client_updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    document: Mapped[Document] = relationship(back_populates="progress")


# ============================================================================
# Cache-integrity invariant (PR-C, 2026-05-16)
# ----------------------------------------------------------------------------
# `book_insights` is a SHARED CACHE: one row serves every tenant who requests
# the same identity+model+prompt+tone. The cross-tenant cache-hit property is
# load-bearing for hosted Quinio Cloud AI economics.
#
# Therefore this table MUST NOT carry `user_id`, `tenant_id`, `subject`, or
# any other principal column read for cache decisions. Per-call audit and
# billing attribution live in `ai_generation_log` (FK to book_insights.id).
#
# `generated_by` is grandfathered: a NOT NULL column from before this
# invariant existed. PR-C stops reading it; a follow-up will null it; a
# later migration will drop it. Until then it is write-only legacy.
# ============================================================================
class BookInsight(Base):
    __tablename__ = "book_insights"
    # All uniqueness/indexes for this table are PARTIAL (depend on `superseded_at`).
    # They live in the Alembic migration only — partial indexes can't be expressed
    # declaratively on the model.

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    metadata_id: Mapped[str | None] = mapped_column(String, nullable=True)
    content_hash: Mapped[str] = mapped_column(String, nullable=False)
    # Phase 0, task F-1: identity-hash algorithm version. NOT part of the
    # cache key (see architect decision in Phase 0 plan): treated as row-
    # freshness metadata only. A higher-version client hitting an existing
    # cache row upgrades the persisted value via max(existing, incoming).
    # CHECK constraint lives in migration `ai_007`.
    identity_hash_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1"), default=1
    )
    model_id: Mapped[str] = mapped_column(String, nullable=False)
    prompt_version: Mapped[str] = mapped_column(String, nullable=False)
    # Part of the cache key so users with different AiStyle.tone get their own
    # generations (`neutral` is the universal default).
    tone: Mapped[str] = mapped_column(
        String, nullable=False, server_default=text("'neutral'"), default="neutral"
    )
    # Part of the cache key so users with different AiStyle.language get their
    # own generations. `'auto'` (the universal default) stays the cache-key
    # value, but in the prompt it resolves to the book's own metadata language
    # (PROMPT_VERSION 6); it is NOT replaced by the resolved code here.
    language: Mapped[str] = mapped_column(
        String, nullable=False, server_default=text("'auto'"), default="auto"
    )
    sources_used: Mapped[list[str]] = mapped_column(ARRAY(String), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    sources: Mapped[list[dict]] = mapped_column(JSON, nullable=False)
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    generated_by: Mapped[str] = mapped_column(String, nullable=False)
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    previous_insight_ids: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)


class UserAIPreference(Base):
    __tablename__ = "user_ai_preferences"

    provider_id: Mapped[str | None] = mapped_column(String(32), nullable=True)

    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    ai_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    # Persisted as JSON; defaults live in api/ai_schemas.AiStyle so the migration
    # never needs to change when we add a new knob.
    style: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# Issue #102: AI settings an admin saved on the status page, one row per
# setting, keyed by its `Settings` field name. `value` is text; parsing and
# precedence (environment first) live in `core/runtime_settings.py`.
# Migration `ai_008`.
class ServerSetting(Base):
    __tablename__ = "server_settings"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str] = mapped_column(String, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_by: Mapped[str] = mapped_column(String, nullable=False)


# Cache-integrity invariant: shared cache, MUST NOT carry tenant columns.
# See the comment above BookInsight for the full rule.
class ExternalSourceCacheEntry(Base):
    __tablename__ = "external_source_cache"

    source: Mapped[str] = mapped_column(String, primary_key=True)
    key: Mapped[str] = mapped_column(String, primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# Cache-integrity invariant: shared cache, MUST NOT carry tenant columns.
# See the comment above BookInsight for the full rule. One row is the tidied
# record of one book as one set of fields describes it: `key` hashes the
# canonical identity together with those fields (see core/ai/details.py), so a
# reader who sends false fields only ever writes a row nobody else reads.
# Migration `ai_012`.
class BookDetails(Base):
    __tablename__ = "book_details"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    # "metadata_id:..." or "content_hash:...", kept to trace a row to its book.
    identity: Mapped[str] = mapped_column(String, nullable=False)
    # The tidied title, authors and description a reader sent, guarded; no
    # account id is stored, so the row is shared like ``book_insights``.
    record: Mapped[dict] = mapped_column(JSON, nullable=False)
    design: Mapped[dict] = mapped_column(JSON, nullable=False)
    model_id: Mapped[str] = mapped_column(String, nullable=False)
    prompt_version: Mapped[str] = mapped_column(String, nullable=False)
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class BookCoverArt(Base):
    """The painted background of a designed cover, one per shared details
    record, and the single attempt that made it (ai_013). No user column:
    like the record it is shared by every reader of the same book."""

    __tablename__ = "book_cover_art"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'painted', 'failed')", name="ck_book_cover_art_status"
        ),
        CheckConstraint(
            "(status = 'painted') = (image IS NOT NULL AND digest IS NOT NULL)",
            name="ck_book_cover_art_image",
        ),
        CheckConstraint(
            "image IS NULL OR octet_length(image) <= 524288", name="ck_book_cover_art_size"
        ),
    )

    key: Mapped[str] = mapped_column(
        String(64), ForeignKey("book_details.key", ondelete="CASCADE"), primary_key=True
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    # JPEG, 600 x 900, the title band left to the renderer.
    image: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True, deferred=True)
    digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model_id: Mapped[str] = mapped_column(String, nullable=False)
    error_class: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attempted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class BookDetailsReader(Base):
    """Which shared record a reader was last given for a book, so another
    device that sends different fields for the same book is answered with it
    instead of a second tidy. Private to the reader: it only ever chooses
    among records for that reader's own lookups."""

    __tablename__ = "book_details_reader"

    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    # SHA-256 of the canonical identity ("metadata_id:..." or "content_hash:...").
    identity_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class AIUsageDaily(Base):
    __tablename__ = "ai_usage_daily"

    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"), default=0)
    regen_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    # pr-β (Bundle 3, coordinator §3.11): per-user, per-UTC-day counter for
    # POST /ai/v1/profile/refresh. Bumped from refresh_profile() once the
    # cap check passes; left at 0 in the low-data short-circuit path so a
    # 0-finished-books user is never blocked by quota.
    profile_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )


class AIGenerationLog(Base):
    """Per-call audit row.

    One row per AI-flavored call against the shared cache. ``kind`` discriminates
    the row family (added in ai_006):

      'insight' — single-book insight generation (PR-C); book_insight_id NOT NULL.
      'profile' — per-user reader profile refresh (pr-β); book_insight_id NULL.
      'promote' — catalog→EPUB identity copy (PR-ζ, wired in pr-β);
                  book_insight_id NOT NULL (points at the copied row at the
                  ``to`` identity). weight=0 against the daily quota.
      'details': one tidy of a book's details (ai_012); book_insight_id NULL.
      'cover_art': one painting of a cover's artwork (ai_013); book_insight_id
                  NULL. Never charged to the reader.
      'discuss': one question about the reader's highlights (ai_014);
                  book_insight_id NULL. Nothing of the question is stored.

    Cross-field invariant enforced by ``ck_ai_generation_log_kind_fk``:
    profile, details, cover_art and discuss rows MUST have book_insight_id NULL; insight/promote
    rows MUST have it non-null. ``_log_generation()`` raises ValueError BEFORE the DB
    round-trip if a caller violates this.

    ``status`` is permissive ('hit' | 'miss' | 'error'):
      'hit'   — cache or singleflight collapse, no LLM call.
      'miss'  — LLM call executed.
      'error' — generation failed mid-flight.
    """

    __tablename__ = "ai_generation_log"
    __table_args__ = (
        CheckConstraint(
            "status IN ('hit', 'miss', 'error')",
            name="ck_ai_generation_log_status",
        ),
        CheckConstraint(
            "kind IN ('insight', 'profile', 'promote', 'details', 'cover_art', 'discuss')",
            name="ck_ai_generation_log_kind",
        ),
        CheckConstraint(
            "(kind IN ('profile', 'details', 'cover_art', 'discuss') "
            "AND book_insight_id IS NULL) "
            "OR (kind IN ('insight', 'promote') AND book_insight_id IS NOT NULL)",
            name="ck_ai_generation_log_kind_fk",
        ),
        Index("ix_ai_generation_log_tenant_created", "tenant_id", "created_at"),
        Index("ix_ai_generation_log_book_insight", "book_insight_id"),
        Index(
            "ix_ai_generation_log_profile",
            "tenant_id",
            "subject",
            "created_at",
            postgresql_where=text("kind = 'profile'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # ai_006: nullable for kind='profile' rows (no parent BookInsight).
    book_insight_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("book_insights.id", ondelete="CASCADE"),
        nullable=True,
    )
    # ai_006: discriminator across the audit row families. Default values
    # are NOT set at the column level — every caller must specify kind
    # explicitly (the migration's server_default was dropped after backfill).
    kind: Mapped[str] = mapped_column(String, nullable=False)
    tenant_id: Mapped[str] = mapped_column(
        String, nullable=False, server_default=text("'local'"), default="local"
    )
    subject: Mapped[str] = mapped_column(String, nullable=False)
    request_id: Mapped[str | None] = mapped_column(String, nullable=True)
    model_id: Mapped[str] = mapped_column(String, nullable=False)
    prompt_version: Mapped[str] = mapped_column(String, nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False)
    error_class: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# ============================================================================
# Scoped alias table (PR2, 2026-05-16)
# ----------------------------------------------------------------------------
# `insight_identity_aliases` maps non-canonical identity hints (`opds_href`,
# `opds_dc_id`, `isbn`) to canonical schemes (`metadata_id`,
# `content_hash`). The resolver runs BEFORE every cache lookup,
# generation-lock acquisition, regenerate, and invalidate.
#
# `user_id` is INTENTIONAL cache-key scoping, NOT a tenant-leak:
#   - Global aliases (user_id IS NULL): `metadata_id`, `content_hash`,
#     `isbn`. These are universally stable across instances.
#   - User-scoped aliases (user_id = <calibre-web user>): `opds_href`,
#     `opds_dc_id`. The same OPDS string can mean different books on
#     different calibre-web instances, so they must not cross-contaminate.
#
# Cache-key audit test split (PR2 §4): this table appears in
# `SCOPED_ALIAS_TABLES`, NOT `SHARED_CACHE_TABLES`. The `user_id` column
# is required (the inverse-property test catches a refactor that removes
# it); tenant columns (`tenant_id`, `subject`, `principal_id`) are still
# forbidden.
# ============================================================================
class InsightIdentityAlias(Base):
    __tablename__ = "insight_identity_aliases"
    __table_args__ = (
        CheckConstraint(
            "canonical_scheme IN ('metadata_id', 'content_hash')",
            name="ck_insight_identity_aliases_canonical_scheme",
        ),
        CheckConstraint(
            "alias_scheme <> canonical_scheme OR alias_value <> canonical_value",
            name="ck_insight_identity_aliases_alias_not_canonical",
        ),
        Index(
            "uq_insight_identity_aliases_scoped",
            "alias_scheme",
            "alias_value",
            "user_id",
            unique=True,
            postgresql_where=text("user_id IS NOT NULL"),
        ),
        Index(
            "uq_insight_identity_aliases_global",
            "alias_scheme",
            "alias_value",
            unique=True,
            postgresql_where=text("user_id IS NULL"),
        ),
        Index(
            "ix_insight_identity_aliases_canonical",
            "canonical_scheme",
            "canonical_value",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    alias_scheme: Mapped[str] = mapped_column(String, nullable=False)
    alias_value: Mapped[str] = mapped_column(String, nullable=False)
    canonical_scheme: Mapped[str] = mapped_column(String, nullable=False)
    canonical_value: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# ============================================================================
# `library_items` (PR1, 2026-05-16) — `progress` branch.
# ----------------------------------------------------------------------------
# Per-user mirror of the on-device library. USER-SCOPED: `user_id` is part of
# every uniqueness constraint and index. Not shared cache; the cache-key audit
# does not cover this table.
#
# Identity contract (per `.claude/local/quire-ai/2026-05-16-next-deliverables.md`
# §"Identity hierarchy"):
# - `content_hash` is the floor and is mandatory.
# - `metadata_id` is opportunistic; clients backfill it once OPF parsing yields
#   one. PR2 (identity aliases) will reconcile conflicting metadata_ids; PR1
#   refuses to silently merge and returns 409.
#
# Soft-delete only: PR1 never hard-deletes from this table. Every state change
# (create / update / delete / reactivate) advances `updated_at` so the
# `GET ?since=` delta endpoint can deliver tombstones reliably; idempotent
# DELETE on an already-deleted row preserves both timestamps.
# ============================================================================
class LibraryItem(Base):
    __tablename__ = "library_items"
    # All uniqueness/indexes for this table are defined in the Alembic
    # migration (partial unique on `metadata_id`, partial alive series index,
    # etc.). Partial indexes can't be expressed declaratively on the model.

    pk: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String, nullable=False)
    metadata_id: Mapped[str | None] = mapped_column(String, nullable=True)
    content_hash: Mapped[str] = mapped_column(String, nullable=False)
    # Phase 0, task F-1: identity-hash algorithm version (see Document for
    # full rationale). The CHECK constraint is declared in the alembic
    # migration `progress_003` because partial-index-style metadata for
    # this table lives there.
    identity_hash_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1"), default=1
    )
    title: Mapped[str] = mapped_column(String, nullable=False)
    authors: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list
    )
    series_name: Mapped[str | None] = mapped_column(String, nullable=True)
    series_index: Mapped[Decimal | None] = mapped_column(Numeric, nullable=True)
    isbn: Mapped[str | None] = mapped_column(String, nullable=True)
    language: Mapped[str | None] = mapped_column(String, nullable=True)
    subjects: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list
    )
    opds_href: Mapped[str | None] = mapped_column(String, nullable=True)
    # Client-chosen UUID of the saved catalog the book came from. Loose
    # reference on purpose: no foreign key to any catalogs table.
    catalog_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ============================================================================
# `book_themes` (PR3, 2026-05-17) — `ai` branch.
# ----------------------------------------------------------------------------
# SHARED CACHE side-table for `book_insights`. Per the cache-integrity
# invariant (see the BookInsight block comment): NO `user_id`, NO
# `tenant_id`, NO `subject`. Per-tenant audit lives in
# `ai_generation_log`; per-user library filtering happens via the join to
# `library_items` in PR9.
#
# Cascade: `ON DELETE CASCADE` on the FK to `book_insights.id` means
# `invalidate` (which DELETEs the parent) drops the children for free.
# `regenerate` is supersede-not-delete, so old theme rows survive for
# audit history alongside the new live row's themes. PR9 MUST filter
# `book_insights.superseded_at IS NULL` on the join to avoid
# double-counting regenerated insights.
#
# Composite PK `(book_insight_id, theme)`: one row per (insight, theme)
# pair, no duplicates. The PK's leftmost column covers the FK cascade
# lookup, so we do NOT need a separate index on `book_insight_id`. The
# `theme` index covers PR9-style `GROUP BY theme` queries.
#
# Confidence band semantics (see quinio_server.core.ai.themes.normalize_theme):
#   * 1.0 — the model picked a controlled-vocab term
#   * 0.5 — off-vocab raw passthrough (or empty-input fallback to "other")
# ============================================================================
class BookTheme(Base):
    __tablename__ = "book_themes"
    __table_args__ = (Index("ix_book_themes_theme", "theme"),)

    book_insight_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("book_insights.id", ondelete="CASCADE"),
        primary_key=True,
    )
    theme: Mapped[str] = mapped_column(String, primary_key=True)
    confidence: Mapped[float] = mapped_column(
        Float, nullable=False, server_default=text("1.0"), default=1.0
    )


# ============================================================================
# `reader_profiles` (pr-α / Bundle 3, 2026-05-20) — `ai` branch.
# ----------------------------------------------------------------------------
# Per-user reader profile cache. USER-SCOPED — `(tenant_id, subject)` is the
# composite primary key. **NOT shared cache**: the cache-integrity invariant
# documented above `BookInsight` does NOT apply here. The cache namespace is
# distinct from `book_insights` (different `prompt_version` constant —
# `READER_PROFILE_PROMPT_VERSION`, introduced in pr-β).
#
# pr-α never writes a row; the table is populated by pr-β's
# `POST /ai/v1/profile/refresh`. The read endpoint (`GET /ai/v1/profile`,
# in this PR) returns 404 when no row exists.
#
# `input_fingerprint` is the 16-hex-char SHA-256 prefix of the stats blob
# used to compute the profile (Lock #12 / coordinator §3.6). VARCHAR(16)
# pins the width at the column level. Nullable here because pr-α never
# writes it; pr-β writes a non-null value on every refresh.
# ============================================================================
class ReaderProfile(Base):
    __tablename__ = "reader_profiles"

    tenant_id: Mapped[str] = mapped_column(String, primary_key=True)
    subject: Mapped[str] = mapped_column(String, primary_key=True)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    model_id: Mapped[str] = mapped_column(String, nullable=False)
    prompt_version: Mapped[str] = mapped_column(String, nullable=False)
    # VARCHAR(16): 16-hex-char SHA-256 prefix (Lock #12, coordinator §3.6).
    input_fingerprint: Mapped[str | None] = mapped_column(String(16), nullable=True)
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# ============================================================================
# Native auth (Phase 0, task S-1) — `auth` branch.
# ----------------------------------------------------------------------------
# Email/password + opaque session token storage for the Cloud product. The
# OSS server keeps CalibreWeb Basic auth as default; these tables only get
# populated when `QUINIO_SERVER_AUTH_BACKEND=native`. They are always
# materialized regardless of mode (the `auth` Alembic branch is unconditional)
# so the schema is stable across deployments.
#
# Scope discipline (per 2026-05-22-quire-monetization-design.md
# "Architectural changes → Thin auth abstraction in `quinio_server`"):
# self-host UX polish (password reset, recovery flows, abuse handling) is
# explicitly deferred. These tables ship only the minimum Cloud needs.
#
# user_id namespace: a NativeUser surfaces in existing user-scoped tables
# (Document.user_id, LibraryItem.user_id, user_ai_preferences.user_id,
# ai_usage_daily.user_id) as the string `"native:<id>"`. Calibre users keep
# their lowercase CWA username. Email is the login identity, NOT the storage
# identity, so renaming an email never rewrites user-scoped rows.
# ============================================================================
class NativeUser(Base):
    __tablename__ = "native_users"
    __table_args__ = (
        # The application always lowercases+casefolds before INSERT; the
        # CHECK guarantees the stored value is canonical at the DB layer,
        # so a buggy writer can't sneak an inconsistent casing past the
        # unique index. `casefold()` is not exposed in Postgres, so we
        # use the closest available rule (`lower()`) at the DB level. The
        # app-side canonicalization is stricter (NFKC + casefold) — the
        # DB check is the floor, not the ceiling.
        CheckConstraint("email = lower(email)", name="ck_native_users_email_lower"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    # Argon2id PHC string. Stored verbatim; never compared to anything other
    # than the configured PasswordHasher.
    password_hash: Mapped[str] = mapped_column(String, nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class CalibreAccountBinding(Base):
    """Reserved legacy storage scope, retained when the native identity is deleted."""

    __tablename__ = "calibre_account_bindings"

    calibre_user_id: Mapped[str] = mapped_column(String, primary_key=True)
    native_user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("native_users.id", ondelete="SET NULL"), unique=True
    )
    # Set only when the reader migrated themselves; opens the device claim window.
    self_migrated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class NativeSession(Base):
    __tablename__ = "native_sessions"
    __table_args__ = (
        Index("ix_native_sessions_user", "user_id"),
        # Sweepers (future) will scan expired rows; index keeps that cheap.
        Index("ix_native_sessions_expires", "expires_at"),
    )

    # PRIMARY KEY is the sha256(token) hex digest. The raw token never lives
    # in the DB, only in the client's Bearer header. Compromise of the DB
    # therefore does not yield active session secrets.
    token_hash: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("native_users.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # NULL while the session is live; set to revocation time by `logout`.
    # A revoked session is rejected even before its expires_at fires.
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    kind: Mapped[str] = mapped_column(String, nullable=False, default="api", server_default="api")
    device_name: Mapped[str | None] = mapped_column(String)


# Synced catalogs — `catalogs` branch, always materialized like `auth`.
class AccountCatalog(Base):
    """A book catalog saved to a Quire account and synced to its devices.

    The full address goes inside ``secret`` with the login, because some
    catalogs (Kavita) embed an account key in the URL path. ``host`` is
    scheme and host only, safe to show and to log. ``secret`` is sealed by
    ``core.catalog_secrets`` and bound to this row's ``(user_id, id)``.
    """

    __tablename__ = "account_catalogs"
    __table_args__ = (
        CheckConstraint("kind IN ('calibre', 'opds')", name="ck_account_catalogs_kind"),
    )

    # The account's storage user id, as in every other user-scoped table.
    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    # Chosen by the client, so a retried create lands on the same row.
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    name: Mapped[str] = mapped_column(String(60), nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    host: Mapped[str] = mapped_column(String, nullable=False)
    secret: Mapped[str] = mapped_column(String, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ConvertJob(Base):
    """A PDF to EPUB conversion started from an app (``/convert/v1``).

    The PDF and the EPUB live in the conversion folder (``core.convert``), never
    here. ``failure_code`` is set when ``state`` is ``failed``; ``summary`` holds
    what the owner is shown (review pages, issue counts, a short reason).
    """

    __tablename__ = "convert_jobs"
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_convert_jobs_user_key"),
        CheckConstraint(
            "state IN ('created', 'queued', 'running', 'ready', 'review', 'failed', "
            "'cancelled', 'acknowledged', 'expired')",
            name="ck_convert_jobs_state",
        ),
        Index("ix_convert_jobs_user_created", "user_id", "created_at"),
        Index("ix_convert_jobs_state", "state"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    # The owner's storage user id, as in every other user-scoped table.
    user_id: Mapped[str] = mapped_column(String, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    mode: Mapped[str] = mapped_column(String, nullable=False)
    source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    engine_revision: Mapped[str | None] = mapped_column(String, nullable=True)
    state: Mapped[str] = mapped_column(String, nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False)
    failure_code: Mapped[str | None] = mapped_column(String, nullable=True)
    result_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    result_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
