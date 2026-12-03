"""Pydantic schemas for the /ai/v1 surface and the persisted insight payload.

The structured BookInsight schema is also passed to the LLM as a JSON Schema
in the `response_format` of the chat completion request, so its shape is
load-bearing on both ends.
"""

from datetime import datetime
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
    model_validator,
)

# Full ISO 639-1 set (184 codes, current as of 2024). Frozen so a future
# AiStyle.language="zz" (regex-valid but not a real language) gets a 422
# instead of being silently accepted and propagated into the cache key.
ISO_639_1_CODES: frozenset[str] = frozenset(
    {
        "aa",
        "ab",
        "ae",
        "af",
        "ak",
        "am",
        "an",
        "ar",
        "as",
        "av",
        "ay",
        "az",
        "ba",
        "be",
        "bg",
        "bh",
        "bi",
        "bm",
        "bn",
        "bo",
        "br",
        "bs",
        "ca",
        "ce",
        "ch",
        "co",
        "cr",
        "cs",
        "cu",
        "cv",
        "cy",
        "da",
        "de",
        "dv",
        "dz",
        "ee",
        "el",
        "en",
        "eo",
        "es",
        "et",
        "eu",
        "fa",
        "ff",
        "fi",
        "fj",
        "fo",
        "fr",
        "fy",
        "ga",
        "gd",
        "gl",
        "gn",
        "gu",
        "gv",
        "ha",
        "he",
        "hi",
        "ho",
        "hr",
        "ht",
        "hu",
        "hy",
        "hz",
        "ia",
        "id",
        "ie",
        "ig",
        "ii",
        "ik",
        "io",
        "is",
        "it",
        "iu",
        "ja",
        "jv",
        "ka",
        "kg",
        "ki",
        "kj",
        "kk",
        "kl",
        "km",
        "kn",
        "ko",
        "kr",
        "ks",
        "ku",
        "kv",
        "kw",
        "ky",
        "la",
        "lb",
        "lg",
        "li",
        "ln",
        "lo",
        "lt",
        "lu",
        "lv",
        "mg",
        "mh",
        "mi",
        "mk",
        "ml",
        "mn",
        "mr",
        "ms",
        "mt",
        "my",
        "na",
        "nb",
        "nd",
        "ne",
        "ng",
        "nl",
        "nn",
        "no",
        "nr",
        "nv",
        "ny",
        "oc",
        "oj",
        "om",
        "or",
        "os",
        "pa",
        "pi",
        "pl",
        "ps",
        "pt",
        "qu",
        "rm",
        "rn",
        "ro",
        "ru",
        "rw",
        "sa",
        "sc",
        "sd",
        "se",
        "sg",
        "si",
        "sk",
        "sl",
        "sm",
        "sn",
        "so",
        "sq",
        "sr",
        "ss",
        "st",
        "su",
        "sv",
        "sw",
        "ta",
        "te",
        "tg",
        "th",
        "ti",
        "tk",
        "tl",
        "tn",
        "to",
        "tr",
        "ts",
        "tt",
        "tw",
        "ty",
        "ug",
        "uk",
        "ur",
        "uz",
        "ve",
        "vi",
        "vo",
        "wa",
        "wo",
        "xh",
        "yi",
        "yo",
        "za",
        "zh",
        "zu",
    }
)


class DocumentIdentity(BaseModel):
    """Identifier(s) for a book on the AI surface.

    The two canonical schemes are `metadata_id` (derived from EPUB OPF)
    and `content_hash` (sha256 of the EPUB body). PR2 makes `content_hash`
    OPTIONAL so the catalog-preview flow (PR7) can request insights before
    the book is downloaded, using only alias fields.

    The orchestrator's `_resolve_canonical` step walks all supplied hints
    in identity-hierarchy order and resolves to a canonical via the
    `insight_identity_aliases` table; the API layer raises 422 if no hint
    can be resolved on a write path.

    Unknown keys are ignored. Apps still send `calibre_book_id`, a Calibre-Web
    book number that is not unique across servers, so it must stay ignored.
    """

    # Canonicals (at least one of these OR a resolvable alias must be set)
    metadata_id: str | None = None
    content_hash: str | None = None

    # Phase 0, task F-1: identity-hash algorithm version. Default `1` keeps
    # pre-versioning clients compatible; the server's write paths apply
    # `max(existing, incoming)` so an old client cannot downgrade a row.
    identity_hash_version: int = Field(default=1, ge=1)

    # Alias hints (PR2). All optional. The resolver maps them to a
    # canonical via insight_identity_aliases when present.
    opds_href: str | None = None
    opds_dc_id: str | None = None
    isbn: str | None = None

    def alias_dict(self) -> dict[str, str]:
        """Return a dict of all non-None identity hints (canonicals + aliases)."""
        out: dict[str, str] = {}
        for k in (
            "metadata_id",
            "content_hash",
            "opds_dc_id",
            "isbn",
            "opds_href",
        ):
            v = getattr(self, k, None)
            if v is not None:
                out[k] = v
        return out


class MetadataBundle(BaseModel):
    """Book metadata block driving the AI insight prompt + retrieval.

    Phase 0, task S-3: this block is supplied by the client as the
    authoritative source of metadata for the request. The optional
    deprecated server-side fallback (when ``ai_metadata_server_lookup_enabled``
    is True) reconstructs the same shape from the caller's local
    ``library_items`` row.

    Field-level length caps bound the LLM prompt size and protect against
    accidental large payloads / prompt-injection vectors. They are loose
    enough to accommodate real-world OPF + Calibre metadata.
    """

    # Title is required: the prompt cannot identify the work without it.
    title: str = Field(min_length=1, max_length=512)
    author: str | None = Field(default=None, max_length=512)
    language: str | None = Field(default=None, max_length=32)
    isbn: str | None = Field(default=None, max_length=64)
    publisher: str | None = Field(default=None, max_length=256)
    publish_date: str | None = Field(default=None, max_length=32)
    subjects: list[str] = Field(default_factory=list, max_length=64)
    description: str | None = Field(default=None, max_length=4096)
    series_name: str | None = Field(default=None, max_length=256)
    series_position: int | None = Field(default=None, ge=0, le=10_000)

    @field_validator("subjects")
    @classmethod
    def _validate_subject_items(cls, v: list[str]) -> list[str]:
        # Per-item length cap; rejects rather than truncates so a regression
        # in client OPF parsing surfaces as a 422 instead of silent data loss.
        for s in v:
            if not isinstance(s, str):
                raise ValueError("subjects entries must be strings")
            if len(s) > 80:
                raise ValueError("each subject must be <= 80 chars")
        return v


class Citation(BaseModel):
    kind: Literal["wikipedia", "openlibrary", "opf", "model"]
    title: str
    url: str | None = None
    snippet: str = ""


class AuthorInsight(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bio: str | None = None
    notable_works: list[str] | None = None


class SeriesInsight(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    position: int | None = None
    context: str | None = None


class ComparativeAnchor(BaseModel):
    """One entry of ``BookInsightPayload.comparative_anchors``.

    ``similar_in`` MUST be specific (e.g. "both use the school dormitory as a
    closed-society lab"), NOT genre-level ("both are dystopias"). ``different_in``
    is optional; included only when the model can articulate a non-trivial
    contrast.

    Sanity filtering: callers should drop entries whose ``book`` or ``author``
    or ``similar_in`` is blank/whitespace; the server's ``model_validator`` on
    ``BookInsightPayload`` does this automatically.
    """

    model_config = ConfigDict(extra="forbid")

    book: str
    author: str
    similar_in: str
    different_in: str | None = None


class BookInsightPayload(BaseModel):
    """The structured body of a book insight. Stored verbatim in book_insights.payload.

    Field order is the reading order for BookDetailScreen — the model is
    instructed to generate keys in declared order, which keeps the streaming
    narrative coherent (intro before analysis, etc.).

    ``themes`` (PR3, schema v3): controlled-vocabulary topic tags. The model
    is instructed to pick from ``quinio_server.core.ai.themes.CONTROLLED_THEMES``;
    off-vocab strings are preserved verbatim and surface in ``book_themes``
    at confidence 0.5. The payload field is the source of truth for the
    client; ``book_themes`` is the SQL-queryable mirror for aggregate stats.
    Old v2 payloads (no ``themes`` key) deserialize cleanly with themes=None.

    ``theme_analysis``, ``craft_notes``, ``comparative_anchors``,
    ``distinctive_take``, ``discussion_prompts`` (PR-ε, schema v4): per-book
    depth fields. All optional; null defaults so old cached v3 payloads
    deserialize unchanged. The model emits all schema-v4 keys in a single
    structured call. ``theme_analysis`` is hard-capped at 2 keys (validator
    REJECTS >2); ``comparative_anchors`` are sanitized (blank-entry drop,
    cap-at-4) and display-only. After generation the orchestrator drops the
    ones Open Library does not list (``InsightOrchestrator._checked_anchors``).

    ``curiosities`` (schema v5): a small "Curiosities" section of trivia
    about the book or its author. Optional and null by default, so v4 and
    older rows deserialize unchanged. Sanitized like ``comparative_anchors``
    (blank-entry drop, cap-at-3).
    """

    model_config = ConfigDict(extra="forbid")

    intro: str | None = None
    author: AuthorInsight | None = None
    series: SeriesInsight | None = None
    analysis: str | None = None
    content_warnings: list[str] | None = None
    themes: list[str] | None = None
    # v4 (PR-ε): deeper per-book content. All optional and all nullable so
    # old cached v3 rows (and even v2) deserialize cleanly. The model emits
    # all schema-v4 keys in a single structured call.
    theme_analysis: dict[str, str] | None = None
    craft_notes: str | None = None
    comparative_anchors: list[ComparativeAnchor] | None = None
    distinctive_take: str | None = None
    # v5: trivia about the book or its author.
    curiosities: list[str] | None = None
    discussion_prompts: list[str] | None = None
    confidence: Literal["high", "medium", "low"] = "low"
    schema_version: int = 5

    @model_validator(mode="after")
    def _enforce_caps_and_sanitize(self) -> "BookInsightPayload":
        # theme_analysis: REJECT >2 keys. We reject (not truncate) so a
        # prompt regression that lets the model emit 3+ keys surfaces in
        # tests instead of being silently masked.
        if self.theme_analysis is not None and len(self.theme_analysis) > 2:
            raise ValueError(
                f"theme_analysis must have at most 2 entries, got {len(self.theme_analysis)}"
            )
        # comparative_anchors: sanitize. Drop entries with blank/whitespace
        # book/author/similar_in. Cap at 4 (drop extras at the tail).
        if self.comparative_anchors is not None:
            cleaned = [
                a
                for a in self.comparative_anchors
                if a.book.strip() and a.author.strip() and a.similar_in.strip()
            ]
            self.comparative_anchors = cleaned[:4] if cleaned else None
        # curiosities: same sanitizing, capped at 3 to keep the section small.
        if self.curiosities is not None:
            kept = [c for c in self.curiosities if c.strip()]
            self.curiosities = kept[:3] if kept else None
        return self


class BookInsightResponse(BaseModel):
    """What the client sees from /ai/v1/insights/*."""

    payload: BookInsightPayload
    sources: list[Citation]
    model_id: str
    prompt_version: str
    generated_at: str  # ISO-8601
    # Phase 0, task F-1: identity-hash algorithm version of the persisted
    # row this response represents. Clients use this to decide whether to
    # recompute their local hash on the next sync (when their computed
    # version > N). Defaults to `1` for older serialized rows that
    # pre-date the column.
    identity_hash_version: int = 1


class InsightLookupBody(BaseModel):
    """Body of ``POST /ai/v1/insights/lookup``.

    Phase 0, task S-3: ``bundle`` is now optional. The push-model API treats
    client-supplied metadata as authoritative — when present the server
    uses it directly. When absent, the server returns 400 unless the
    deprecated ``ai_metadata_server_lookup_enabled`` flag is set, in which
    case it falls back to reconstructing the bundle from the caller's
    local ``library_items`` row. The fallback is kept only for the
    duration of the OSS push-model migration; S-4 will surface the
    deprecation message and a future release will remove it entirely.
    """

    model_config = ConfigDict(extra="forbid")

    identity: DocumentIdentity
    bundle: MetadataBundle | None = None


class InsightGetBody(BaseModel):
    identity: DocumentIdentity


class InsightInvalidateBody(BaseModel):
    identity: DocumentIdentity


class InsightPromoteBody(BaseModel):
    """Body of ``POST /ai/v1/insights/promote`` (PR-ζ).

    Carries the ``from`` catalog-side identity (pre-download alias) and the
    ``to`` post-download canonical identity. ``from`` is a Python keyword so
    the Pydantic field is ``from_`` and the wire alias is ``from``.

    ``tone`` and ``language`` mirror the cache-key knobs used elsewhere; they
    default to the universal defaults so callers that do not vary style can
    omit them.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_: DocumentIdentity = Field(alias="from")
    to: DocumentIdentity
    tone: str = "neutral"
    language: str = "auto"


class InsightPromoteResponse(BaseModel):
    """Body of a 200 response from ``POST /ai/v1/insights/promote`` (PR-ζ)."""

    promoted: bool
    insight_id: int | None = None
    already_promoted: bool = False


class InsightSyncCursor(BaseModel):
    """Tuple cursor for ``GET /ai/v1/insights/sync`` pagination (PR-η, Lock #23).

    The cursor is the ``(generated_at, id)`` pair of the LAST item returned
    in the previous page. Strict ``>`` comparison on the next call:
    ``(row.generated_at, row.id) > (since_ts, since_id)``.
    """

    model_config = ConfigDict(extra="forbid")

    generated_at: str  # ISO-8601 UTC
    id: int


class InsightSyncItem(BaseModel):
    """One entry of ``InsightSyncResponse.items``."""

    model_config = ConfigDict(extra="forbid")

    id: int  # server-side BookInsight.id; clients persist it for cursor reconstruction
    identity: DocumentIdentity
    payload: BookInsightPayload
    sources: list[Citation]
    model_id: str
    prompt_version: str
    schema_version: int
    tone: str
    language: str
    generated_at: str  # ISO-8601 UTC


class InsightSyncResponse(BaseModel):
    """Body of ``GET /ai/v1/insights/sync`` (PR-η)."""

    model_config = ConfigDict(extra="forbid")

    items: list[InsightSyncItem]
    server_time: str  # ISO-8601 UTC
    next_cursor: InsightSyncCursor | None = None


class InsightRegenerateBody(BaseModel):
    """Force a fresh generation, marking the existing row as superseded.

    `reason` is appended to the user prompt so the model knows what to fix.
    Rate-limited harder than regular lookup (AI_REGEN_DAILY_LIMIT per user/day).

    Phase 0, task S-3: ``bundle`` is optional and follows the same
    push-model + deprecated-flag fallback semantics as
    ``InsightLookupBody``. The bundle resolution happens BEFORE the
    existing live row is superseded — a missing bundle with the flag
    off short-circuits to 400, so no row is touched.
    """

    model_config = ConfigDict(extra="forbid")

    identity: DocumentIdentity
    bundle: MetadataBundle | None = None
    reason: str = Field(min_length=1, max_length=500)


class AiStyle(BaseModel):
    """User-facing personalization. `tone` and `language` are cache-key knobs:
    they participate in the cache key (columns `book_insights.tone` and
    `book_insights.language`), so users with different combinations get
    separately-cached generations rather than one bleeding into the other.

    `language="auto"` is the universal default and stays the cache-key value,
    but in the prompt it resolves to the book's own metadata language (so a
    French book gets a French insight); it falls back to no language clause
    when the book declares none. Any other value must be a lowercase ISO 639-1
    code (e.g. `"en"`, `"it"`, `"zh"`).
    """

    model_config = ConfigDict(extra="forbid")

    tone: Literal["neutral", "enthusiastic", "scholarly", "casual"] = "neutral"
    language: str = "auto"

    @field_validator("language")
    @classmethod
    def _validate_language(cls, v: str) -> str:
        if v == "auto":
            return v
        if v not in ISO_639_1_CODES:
            raise ValueError(
                "language must be 'auto' or a lowercase ISO 639-1 code (e.g. 'en', 'it')"
            )
        return v


class AIProviderView(BaseModel):
    id: str
    label: str
    base_url_host: str
    model_id: str


class DiscussLimits(BaseModel):
    """Ceilings of POST /ai/v1/highlights/discuss, in characters (Unicode
    code points). The defaults are the limits the server enforces."""

    max_highlights: int = 20
    max_text_chars: int = 2000
    max_note_chars: int = 1000
    max_title_chars: int = 500
    max_authors: int = 10
    max_author_chars: int = 200
    max_question_chars: int = 1000
    max_answer_chars: int = 4000
    max_questions: int = 6
    max_total_chars: int = 60_000
    questions_per_minute: int = 10


class ConfigResponse(BaseModel):
    providers: list[AIProviderView] = Field(default_factory=list)
    provider_id: str = "default"
    configured: bool
    base_url_host: str | None = None
    model_id: str | None = None
    sources_enabled: list[str]
    daily_budget: int  # echoes AI_DAILY_BUDGET so the app can show "X/Y today"
    regen_daily_limit: int
    # PR-η / Lock #24: runtime-resolved PROMPT_VERSION (post-PR-ε sentinel
    # resolution). The Android client reads this so its local-cache PK can
    # invalidate correctly on server-side prompt bumps. Older deploys that
    # do not emit the field decode safely on the Android side because the
    # DTO's default is "1" (the legacy sentinel).
    prompt_version: str = "1"
    # pr-β (Bundle 3, Lock #15 / coordinator §3.5): true when the server is
    # configured with PROGRESS_ENABLED=true, i.e. the /sync/v1/progress
    # surface exists and the reader profile feature is feasible. The Android
    # Insights screen uses this to gate visibility of the profile UI in
    # AI-only deploys.
    progress_supported: bool = True
    # Issue #102: QUINIO_SERVER_AI_TIMEOUT_S rounded up. The Android client
    # waits twice this plus 30 s on generation calls instead of its 60 s
    # OPDS default. None only when AI is disabled; older servers omit it.
    generation_timeout_s: int | None = None
    # QUINIO_SERVER_AI_PROFILE_TIMEOUT_S rounded up. The reader-profile
    # refresh has its own, shorter budget than a regular generation; without
    # this field the Android client sized its profile-refresh wait off
    # generation_timeout_s instead, which is never too short but longer than
    # needed. None only when AI is disabled; older servers omit it.
    profile_timeout_s: int | None = None
    # True when /details/v1 is mounted: book details and designed covers.
    # Older servers omit it.
    details_supported: bool = False
    # True when /details/v1 takes `cover_choice`; older servers reject the
    # field, so clients send it only when this is true.
    cover_choice_supported: bool = False
    # True when `cover_choice: "paint"` can be served: the cover artist is
    # configured. Older servers omit it.
    cover_painting_supported: bool = False
    # True when /convert/v1 is mounted: PDF to EPUB conversion. Works without
    # AI too; `GET /convert/v1/capabilities` is the full answer.
    conversion_supported: bool = False
    # True when POST /ai/v1/highlights/discuss answers, with its limits.
    # Older servers omit both; clients read them as false and null.
    highlights_discuss: bool = False
    highlights_discuss_limits: DiscussLimits | None = None


class DiscussHighlight(BaseModel):
    """One passage the reader picked. Sizes are checked by
    ``core.ai.discuss.check_limits`` so a 422 names the field and the limit."""

    model_config = ConfigDict(extra="forbid")

    n: StrictInt
    text: str
    note: str | None = None
    title: str | None = None
    authors: list[str] = Field(default_factory=list)


class DiscussMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["reader", "assistant"]
    content: str


class DiscussBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    highlights: list[DiscussHighlight]
    messages: list[DiscussMessage]
    provider: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,31}$")


class DiscussResponse(BaseModel):
    answer: str
    cited: list[int]


class DiscussOutput(BaseModel):
    """What the model returns. Both fields required: strict structured output."""

    model_config = ConfigDict(extra="forbid")

    answer: str
    cited: list[int]


class PreferencesResponse(BaseModel):
    provider_id: str = "default"
    ai_enabled: bool
    style: AiStyle


class PreferencesBody(BaseModel):
    """PUT body. Both fields optional so the app can update one without touching the other."""

    ai_enabled: bool | None = None
    style: AiStyle | None = None
    provider_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,31}$")


class QuotaResponse(BaseModel):
    """Body of the 429 response so the app can show a useful message."""

    used: int
    limit: int
    resets_at: str  # ISO-8601, next UTC midnight


class RetrievalSourceHealth(BaseModel):
    """One row in ``AiHealthResponse.retrieval_sources``.

    Tri-state ``reachable``:
      * ``null`` — never observed by this process (fresh start, or no
        lookup has ever consulted this source).
      * ``true`` — last HTTP call to this source completed (any status code).
      * ``false`` — last attempt failed at the transport level (timeout, DNS,
        connection reset, etc.).
    """

    name: str
    reachable: bool | None = None
    last_checked_at: str | None = None  # ISO-8601


class AiHealthResponse(BaseModel):
    """Body of ``GET /ai/v1/health``.

    Process-local snapshot of the most recently observed reachability of the
    AI provider and configured retrieval sources. Reset to all-null on
    process restart. Multi-replica deployments report per-replica state.

    Field semantics:
      * ``provider_reachable`` — tri-state, same shape as
        ``RetrievalSourceHealth.reachable``.
      * ``provider_last_checked_at`` — non-null whenever
        ``provider_reachable`` is non-null.
      * ``model_id`` — most recently observed model on a successful chat
        completion (NOT the configured ``AI_MODEL``; see ``/ai/v1/config``
        for that). Null until the first success.
      * ``last_failure_at`` / ``last_failure_class`` — set when
        ``provider_reachable=false``; cleared on the next success.
    """

    provider_reachable: bool | None = None
    provider_last_checked_at: str | None = None  # ISO-8601
    model_id: str | None = None
    last_failure_at: str | None = None  # ISO-8601
    last_failure_class: str | None = None
    retrieval_sources: list[RetrievalSourceHealth] = Field(default_factory=list)


# ===========================================================================
# Reader Profile (pr-α / Bundle 3) — coordinator §3.2, §3.4, §3.6, Lock #15.
# ---------------------------------------------------------------------------
# Schemas for the user-scoped Reader Profile cache (`reader_profiles` table).
# pr-α defines the shapes and ships the cache-only `GET /ai/v1/profile`
# endpoint; pr-β populates rows via `POST /ai/v1/profile/refresh`.
# ===========================================================================


class AuthorCount(BaseModel):
    """One entry of ``ReaderStats.most_read_authors``."""

    name: str
    count: int


class ReaderStats(BaseModel):
    """Deterministic library statistics surfaced inside ``ReaderProfilePayload``.

    Populated by ``quinio_server.core.ai.service._compute_reader_stats``
    (added in pr-α). pr-α also defines ``books_with_themes_count`` (Lock #15 /
    CC-8) with default 0; pr-β replaces the default with a real count.
    """

    total_books: int
    finished_count: int
    in_progress_count: int
    abandoned_count: int
    # v1 leaves this null. The field exists for forward compatibility so
    # future readers don't have to bump ``schema_version`` to add it.
    avg_session_minutes: float | None = None
    # Capped at 10 entries by ``_compute_reader_stats``.
    finish_rate_by_theme: dict[str, float] = Field(default_factory=dict)
    # Capped at 5 entries by ``_compute_reader_stats``.
    most_read_authors: list[AuthorCount] = Field(default_factory=list)
    # Lock #15 / CC-8: count of library_items with at least one
    # book_insights row where schema_version >= 4 AND superseded_at IS
    # NULL. pr-α defines the field with default 0; pr-β populates inside
    # _compute_reader_stats; pr-γ uses it for the coverage meter and
    # the input_fingerprint.
    books_with_themes_count: int = 0


class BookRec(BaseModel):
    """One recommendation (in-library or discovery) inside a Reader Profile.

    Coordinator §3.4 shape. Schema introduced in pr-α. Only pr-β populates
    ``candidate_id``, ``source_type``, ``source_url``, ``owned_state``
    correctly from the orchestrator. pr-α never writes a ``BookRec``
    itself; the defaults keep the type round-trippable when reading
    legacy / future payloads.
    """

    candidate_id: str | None = None
    title: str
    author: str
    identity: DocumentIdentity | None = None
    source_type: Literal[
        "in_library",
        "discovery_openlibrary",
        "ai_suggested",
    ] = "ai_suggested"
    source_url: str | None = None
    owned_state: Literal["owned_read", "owned_unread", "not_owned"] = "not_owned"
    rationale: str
    sources: list[Citation] | None = None


class ReaderProfilePayload(BaseModel):
    """The structured body of a reader profile. Stored verbatim in
    ``reader_profiles.payload``.
    """

    schema_version: int = 1
    stats: ReaderStats
    narrative: str | None = None
    in_library_recommendations: list[BookRec] = Field(default_factory=list)
    discovery_recommendations: list[BookRec] = Field(default_factory=list)
    # pr-β (Bundle 3, coordinator §3.4): third rec bucket — books the LLM
    # suggests that don't appear in either candidate map. Server populates
    # title + author directly (no candidate_id, no identity, no source_url).
    ai_suggested_recommendations: list[BookRec] = Field(default_factory=list)
    confidence: Literal["high", "medium", "low"] | None = None
    # pr-β (Bundle 3, coordinator §3.6, Lock #12): 16-hex-char SHA-256
    # prefix; non-null on every pr-β-generated payload. Carried inside the
    # payload so /ai/v1/profile responses include it even when the row
    # itself (pr-α schema) carries null.
    input_fingerprint: str | None = None
    # The ISO 639-1 code the narrative and rationales were written in. Profiles
    # from before prompt v2 carry None in storage and were written in English;
    # `GET /ai/v1/profile` reports them as "en".
    language: str | None = None


class _LLMRec(BaseModel):
    """What the model returns for a single recommendation slot. Internal —
    server post-validates and copies trusted fields into ``BookRec``.

    For seeded recs (in-library / discovery), only ``candidate_id`` and
    ``rationale`` are required; the server reconstructs title / author /
    identity / source_url from the trusted candidate map. For
    ``ai_suggested`` recs the model fills ``title`` + ``author`` directly.
    """

    model_config = ConfigDict(extra="forbid")

    candidate_id: str | None = None
    title: str | None = None
    author: str | None = None
    rationale: str


class ReaderProfilePromptOutput(BaseModel):
    """Direct LLM response schema for the reader-profile prompt. Internal —
    NEVER serialized in the public API surface. Coordinator §3.4 / pr-β plan
    §4.4(b).

    The server consumes this, post-filters hallucinated candidate_ids,
    drops owner-overlap discovery recs, and rewrites trusted fields into
    the public ``ReaderProfilePayload`` via the ``_materialize_*`` helpers.
    """

    model_config = ConfigDict(extra="forbid")

    narrative: str | None = None
    confidence: Literal["low", "medium", "high"]
    in_library_recommendations: list[_LLMRec] = Field(default_factory=list, max_length=10)
    discovery_recommendations: list[_LLMRec] = Field(default_factory=list, max_length=10)
    ai_suggested_recommendations: list[_LLMRec] = Field(default_factory=list, max_length=5)


class ReaderProfileResponse(BaseModel):
    """Body of ``GET /ai/v1/profile`` (pr-α, cache-only).

    ``schema_version`` is surfaced top-level (in addition to inside
    ``payload``) so callers can gate compatibility without cracking the
    JSON. ``input_fingerprint`` is null until pr-β starts writing it.
    """

    payload: ReaderProfilePayload
    schema_version: int
    model_id: str
    prompt_version: str
    input_fingerprint: str | None
    generated_at: datetime
