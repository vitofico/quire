package io.theficos.ereader.data.ai

import io.theficos.ereader.core.metadata.MetadataBundle
import io.theficos.ereader.core.model.DocumentIdentity
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

@Serializable
data class AiProviderOption(
    val id: String,
    val label: String,
    @SerialName("base_url_host") val baseUrlHost: String,
    @SerialName("model_id") val modelId: String,
)

@Serializable
data class AiConfig(
    val configured: Boolean,
    @SerialName("base_url_host") val baseUrlHost: String? = null,
    @SerialName("model_id") val modelId: String? = null,
    @SerialName("sources_enabled") val sourcesEnabled: List<String> = emptyList(),
    @SerialName("daily_budget") val dailyBudget: Int = 0,
    @SerialName("regen_daily_limit") val regenDailyLimit: Int = 0,
    // PR-η / Lock #24: server-side runtime-resolved PROMPT_VERSION. Defaults
    // to the legacy sentinel "1" so older deploys (pre-PR-η) that don't emit
    // the field decode safely; new clients re-key their local cache on this
    // value (see InsightEntity PK in :data:local, future work).
    @SerialName("prompt_version") val promptVersion: String = "1",
    // PR-β / coordinator §3.5: server advertises whether the progress-mirror
    // (calibre-web / library upload) is wired. Defaults to `true` so an older
    // deploy that doesn't emit the field is treated as supported — same
    // behavior we had before the field existed.
    @SerialName("progress_supported") val progressSupported: Boolean = true,
    // Issue #102: QUINIO_SERVER_AI_TIMEOUT_S rounded up, so the app can wait
    // at least as long as the server may take. Null on servers that predate
    // the field; AiClient then assumes the server default of 120.
    @SerialName("generation_timeout_s") val generationTimeoutS: Int? = null,
    // Issue #102: QUINIO_SERVER_AI_PROFILE_TIMEOUT_S (server default 90),
    // separate from generation_timeout_s because a profile refresh is
    // capped on its own. Optional and nullable: a server that predates the
    // field omits it, and AiClient then sizes the profile refresh call from
    // generation_timeout_s instead, exactly as it did before this field existed.
    @SerialName("profile_timeout_s") val profileTimeoutS: Int? = null,
    val providers: List<AiProviderOption> = emptyList(),
    @SerialName("provider_id") val providerId: String = "default",
    // True when the server offers book details and covers (`/details/v1`). Older servers omit it.
    @SerialName("details_supported") val detailsSupported: Boolean = false,
    // True when `/details/v1` takes `cover_choice`; a server without the field rejects it with 422.
    @SerialName("cover_choice_supported") val coverChoiceSupported: Boolean = false,
    // True when this server paints cover artwork, the only time `cover_choice: "paint"` may be sent.
    @SerialName("cover_painting_supported") val coverPaintingSupported: Boolean = false,
    // True when the server answers `POST /ai/v1/highlights/discuss`, whose limits come with it. Older servers omit both.
    @SerialName("highlights_discuss") val highlightsDiscuss: Boolean = false,
    @SerialName("highlights_discuss_limits") val highlightsDiscussLimits: DiscussLimits? = null,
)

@Serializable
data class AiStyle(
    val tone: String = "neutral",
    val language: String = "auto",
)

@Serializable
data class AiPreferences(
    @SerialName("ai_enabled") val aiEnabled: Boolean,
    val style: AiStyle = AiStyle(),
    @SerialName("provider_id") val providerId: String = "default",
)

@Serializable
data class AiPreferencesBody(
    @SerialName("ai_enabled") val aiEnabled: Boolean? = null,
    val style: AiStyle? = null,
    @SerialName("provider_id") val providerId: String? = null,
)

@Serializable
data class Citation(
    val kind: String,
    val title: String,
    val url: String? = null,
    val snippet: String = "",
)

@Serializable
data class AuthorInsight(
    val bio: String? = null,
    @SerialName("notable_works") val notableWorks: List<String>? = null,
)

@Serializable
data class SeriesInsight(
    val name: String,
    val position: Int? = null,
    val context: String? = null,
)

@Serializable
data class ComparativeAnchor(
    val book: String,
    val author: String,
    @SerialName("similar_in") val similarIn: String,
    @SerialName("different_in") val differentIn: String? = null,
)

@Serializable
data class BookInsightPayload(
    val intro: String? = null,
    val author: AuthorInsight? = null,
    val series: SeriesInsight? = null,
    val analysis: String? = null,
    @SerialName("content_warnings") val contentWarnings: List<String>? = null,
    // PR-ε v3 catch-up: server-side `themes` field has existed since PR3.
    val themes: List<String>? = null,
    // PR-ε / schema v4 — per-book depth fields. All optional, all default null.
    @SerialName("theme_analysis") val themeAnalysis: Map<String, String>? = null,
    @SerialName("craft_notes") val craftNotes: String? = null,
    @SerialName("comparative_anchors") val comparativeAnchors: List<ComparativeAnchor>? = null,
    @SerialName("distinctive_take") val distinctiveTake: String? = null,
    // Schema v5: trivia about the book or its author. Optional, default null.
    val curiosities: List<String>? = null,
    @SerialName("discussion_prompts") val discussionPrompts: List<String>? = null,
    val confidence: String = "low",
    @SerialName("schema_version") val schemaVersion: Int = 5,
)

@Serializable
data class BookInsightResponse(
    val payload: BookInsightPayload,
    val sources: List<Citation>,
    @SerialName("model_id") val modelId: String,
    @SerialName("prompt_version") val promptVersion: String,
    @SerialName("generated_at") val generatedAt: String,
)

@Serializable
data class InsightLookupBody(
    val identity: DocumentIdentity,
    val bundle: MetadataBundle,
)

@Serializable
data class InsightPromoteBody(
    val from: DocumentIdentity,
    val to: DocumentIdentity,
    val tone: String = "neutral",
    val language: String = "auto",
)

@Serializable
data class InsightPromoteResponse(
    val promoted: Boolean,
    @SerialName("insight_id") val insightId: Long? = null,
    @SerialName("already_promoted") val alreadyPromoted: Boolean = false,
)

/**
 * PR-η: tuple cursor for `GET /ai/v1/insights/sync` pagination (Lock #23).
 *
 * Strict-lexicographic on `(generatedAt, id)`. Persist verbatim between
 * pages — the server is the source of truth for what counts as "next".
 */
@Serializable
data class InsightSyncCursor(
    @SerialName("generated_at") val generatedAt: String,
    val id: Long,
)

@Serializable
data class InsightSyncItem(
    val id: Long,
    val identity: DocumentIdentity,
    val payload: BookInsightPayload,
    val sources: List<Citation>,
    @SerialName("model_id") val modelId: String,
    @SerialName("prompt_version") val promptVersion: String,
    @SerialName("schema_version") val schemaVersion: Int,
    val tone: String,
    val language: String,
    @SerialName("generated_at") val generatedAt: String,
)

@Serializable
data class InsightSyncResponse(
    val items: List<InsightSyncItem>,
    @SerialName("server_time") val serverTime: String,
    @SerialName("next_cursor") val nextCursor: InsightSyncCursor? = null,
)

@Serializable
data class InsightGetBody(val identity: DocumentIdentity)

/** Body of the inner detail object on a 429 response. */
@Serializable
data class QuotaInfo(
    val used: Int,
    val limit: Int,
    @SerialName("resets_at") val resetsAt: String,
)

/**
 * One entry in [AiHealthResponse.retrievalSources].
 *
 * Tri-state [reachable]:
 *  - `null`  → never observed this process lifetime.
 *  - `true`  → last HTTP call to this source completed (any status code).
 *  - `false` → last call failed at the transport level (timeout, DNS, …).
 */
@Serializable
data class RetrievalSourceHealth(
    val name: String,
    val reachable: Boolean? = null,
    @SerialName("last_checked_at") val lastCheckedAt: String? = null,
)

/**
 * Body of `GET /ai/v1/health`. Process-local snapshot from one server replica.
 * On process restart all fields reset to null; that is part of the contract
 * and is rendered as "not yet checked" by the UI.
 */
@Serializable
data class AiHealthResponse(
    @SerialName("provider_reachable") val providerReachable: Boolean? = null,
    @SerialName("provider_last_checked_at") val providerLastCheckedAt: String? = null,
    @SerialName("model_id") val modelId: String? = null,
    @SerialName("last_failure_at") val lastFailureAt: String? = null,
    @SerialName("last_failure_class") val lastFailureClass: String? = null,
    @SerialName("retrieval_sources") val retrievalSources: List<RetrievalSourceHealth> = emptyList(),
)

// ===========================================================================
// Reader Profile (pr-α / Bundle 3) — coordinator §3.2, §3.4, §3.6, Lock #15.
// ---------------------------------------------------------------------------
// DTOs mirroring the server's `ReaderProfileResponse`. `source_type`,
// `owned_state`, and `confidence` are declared as `String` (not enums) so a
// future server bump doesn't crash existing clients on deserialize — Phase 2
// deferral list explicitly notes "Android tolerates unknown enum values".
// ===========================================================================

@Serializable
data class AuthorCountDto(
    val name: String,
    val count: Int,
)

@Serializable
data class ReaderStatsDto(
    @SerialName("total_books") val totalBooks: Int,
    @SerialName("finished_count") val finishedCount: Int,
    @SerialName("in_progress_count") val inProgressCount: Int,
    @SerialName("abandoned_count") val abandonedCount: Int,
    @SerialName("avg_session_minutes") val avgSessionMinutes: Double? = null,
    @SerialName("finish_rate_by_theme") val finishRateByTheme: Map<String, Double> = emptyMap(),
    @SerialName("most_read_authors") val mostReadAuthors: List<AuthorCountDto> = emptyList(),
    // Lock #15 / CC-8. Default 0 until pr-β populates server-side.
    @SerialName("books_with_themes_count") val booksWithThemesCount: Int = 0,
)

@Serializable
data class BookRecDto(
    @SerialName("candidate_id") val candidateId: String? = null,
    val title: String,
    val author: String,
    val identity: DocumentIdentity? = null,
    @SerialName("source_type") val sourceType: String = "ai_suggested",
    @SerialName("source_url") val sourceUrl: String? = null,
    @SerialName("owned_state") val ownedState: String = "not_owned",
    val rationale: String,
    val sources: List<Citation>? = null,
)

@Serializable
data class ReaderProfilePayloadDto(
    @SerialName("schema_version") val schemaVersion: Int = 1,
    val stats: ReaderStatsDto,
    val narrative: String? = null,
    @SerialName("in_library_recommendations") val inLibraryRecommendations: List<BookRecDto> = emptyList(),
    @SerialName("discovery_recommendations") val discoveryRecommendations: List<BookRecDto> = emptyList(),
    // BookRec entries with `source_type == "ai_suggested"`. Defaulted so
    // older server builds (which omit the field) round-trip cleanly.
    @SerialName("ai_suggested_recommendations") val aiSuggestedRecommendations: List<BookRecDto> = emptyList(),
    val confidence: String? = null,
    // The language the narrative and rationales are in. Null (or missing, from
    // servers before profiles had a language) means English.
    val language: String? = null,
)

@Serializable
data class ReaderProfileResponseDto(
    val payload: ReaderProfilePayloadDto,
    @SerialName("schema_version") val schemaVersion: Int,
    @SerialName("model_id") val modelId: String,
    @SerialName("prompt_version") val promptVersion: String,
    @SerialName("input_fingerprint") val inputFingerprint: String? = null,
    @SerialName("generated_at") val generatedAt: String,
)

/**
 * Issue #102: the `detail` object the server sends with 502/504 when the AI
 * provider failed. `message` is for the reader, `hint` for the operator.
 */
@Serializable
data class ProviderErrorDetail(
    val code: String,
    val message: String,
    val hint: String? = null,
    @SerialName("provider_status") val providerStatus: Int? = null,
)
