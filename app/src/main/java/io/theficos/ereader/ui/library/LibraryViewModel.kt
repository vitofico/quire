package io.theficos.ereader.ui.library

import android.content.Context
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import io.theficos.ereader.core.model.Document
import io.theficos.ereader.data.ai.BookDetails
import io.theficos.ereader.data.ai.shownWith
import io.theficos.ereader.data.local.DocumentRepository
import io.theficos.ereader.data.local.ProgressRepository
import io.theficos.ereader.data.sync.SyncEnqueuer
import io.theficos.ereader.data.sync.SyncOrchestrator
import io.theficos.ereader.data.sync.SyncResult
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.flatMapLatest
import kotlinx.coroutines.flow.flowOf
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.launch
import java.io.File

sealed interface LibraryEvent {
    data object RestartFailed : LibraryEvent
    data class RestoreFinished(val summary: io.theficos.ereader.domain.restore.RestoreSummary) : LibraryEvent
    data class RestoreFailed(val message: String) : LibraryEvent
}

@OptIn(ExperimentalCoroutinesApi::class)
class LibraryViewModel(
    private val docs: DocumentRepository,
    private val progress: ProgressRepository,
    private val syncOrchestrator: SyncOrchestrator,
    private val booksDir: File,
    private val libraryPreferencesStore: LibraryPreferencesStore,
    private val nowMillis: () -> Long = System::currentTimeMillis,
    private val syncEnqueuer: (Context) -> Unit = { SyncEnqueuer.enqueue(it, expedited = true, replaceExisting = true) },
    private val credentialStore: io.theficos.ereader.auth.CalibreCredentialStore? = null,
    private val restoreInProgress: (suspend ((Int, Int) -> Unit) -> io.theficos.ereader.domain.restore.RestoreSummary)? = null,
    /** Found and tidied details by book id, shown on the shelf over the book's own. */
    private val shownDetails: Flow<Map<Long, BookDetails>> = flowOf(emptyMap()),
) : ViewModel() {

    val sort: StateFlow<LibrarySort> = libraryPreferencesStore.flow
        .map { it.sort }
        .stateIn(viewModelScope, SharingStarted.Eagerly, libraryPreferencesStore.flow.value.sort)

    val showAbandoned: StateFlow<Boolean> = libraryPreferencesStore.flow
        .map { it.showAbandoned }
        .stateIn(
            viewModelScope,
            SharingStarted.Eagerly,
            libraryPreferencesStore.flow.value.showAbandoned,
        )

    val showFinished: StateFlow<Boolean> = libraryPreferencesStore.flow
        .map { it.showFinished }
        .stateIn(
            viewModelScope,
            SharingStarted.Eagerly,
            libraryPreferencesStore.flow.value.showFinished,
        )

    fun setSort(next: LibrarySort) = libraryPreferencesStore.updateSort(next)

    fun toggleShowAbandoned() =
        libraryPreferencesStore.updateShowAbandoned(!libraryPreferencesStore.flow.value.showAbandoned)

    fun toggleShowFinished() =
        libraryPreferencesStore.updateShowFinished(!libraryPreferencesStore.flow.value.showFinished)

    private val _query = kotlinx.coroutines.flow.MutableStateFlow("")
    val query: StateFlow<String> = _query.asStateFlow()

    fun setQuery(next: String) { _query.value = next }

    /** Null until Room first answers, so nothing mistakes "not loaded yet" for an empty shelf. */
    private val rows: StateFlow<List<LibraryRow>?> =
        docs.observeLibrary()
            .flatMapLatest { docList ->
                if (docList.isEmpty()) flowOf(emptyList())
                else combine(docList.map { d -> progress.observe(d.id).map { d to it } }) { it.toList() }
            }
            .combine(shownDetails) { pairs, details ->
                pairs.map { (d, p) ->
                    LibraryRow(
                        document = d,
                        found = details[d.id],
                        percent = p?.percent ?: 0.0,
                        progressUpdatedAt = p?.updatedAt ?: 0L,
                        finishedAt = p?.finishedAt,
                        abandonedAt = p?.abandonedAt,
                    )
                }
            }
            .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5000), null)

    /**
     * The shelf as shown: sorted, filtered and searched. Null while the library
     * is still loading, which the screen draws as nothing rather than as the
     * empty-shelf message.
     */
    val shelf: StateFlow<LibraryShelf?> =
        combine(rows, libraryPreferencesStore.flow, _query) { list, prefs, q ->
            if (list == null) return@combine null
            val sorted = applySort(list, prefs.sort)
            if (q.isBlank()) {
                // pr-δ: hide abandoned by default; the filter toggle reveals them.
                // Finished books are hidden only on request (issue #141).
                val visible = sorted.filter { row ->
                    (prefs.showAbandoned || row.abandonedAt == null) &&
                        (prefs.showFinished || row.finishedAt == null)
                }
                LibraryShelf(books = visible, hiddenCount = sorted.size - visible.size)
            } else {
                // pr-δ: search bypasses the filters — a user explicitly
                // searching for a title should always be able to find it.
                val needle = q.trim().lowercase()
                LibraryShelf(
                    // The shown details and the book's own, so a book is found by either.
                    books = sorted.filter { row ->
                        listOf(row.shown, row.document).any { book ->
                            book.title.lowercase().contains(needle) ||
                                book.author?.lowercase()?.contains(needle) == true
                        }
                    },
                    hiddenCount = 0,
                )
            }
        }.stateIn(viewModelScope, SharingStarted.WhileSubscribed(5000), null)

    val continueReading: StateFlow<LibraryRow?> = rows
        .map { list ->
            list.orEmpty()
                // pr-δ: abandoned books never re-surface on Continue Reading.
                .filter { it.percent > 0.0001 && it.finishedAt == null && it.abandonedAt == null }
                .maxByOrNull { it.progressUpdatedAt }
        }
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5000), null)

    /**
     * "Continue your series" candidates for the library home shelf. Reactive —
     * re-emits when any `documents` or `progress` row changes.
     *
     * Pure local Room query, no AI, no server call. See PR8.
     */
    val seriesContinuationCandidates: StateFlow<List<Document>> =
        docs.observeSeriesContinuationCandidates()
            .combine(shownDetails) { books, details -> books.map { it.shownWith(details[it.id]) } }
            .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5000), emptyList())

    private val _events = MutableSharedFlow<LibraryEvent>(extraBufferCapacity = 4)
    val events: SharedFlow<LibraryEvent> = _events.asSharedFlow()

    /**
     * True only for a SERVER-BACKED account. An OPDS-only catalog has no
     * quinio-server behind it, so the empty-state restore prompt it gates could
     * never succeed: the use case throws "baseUrl not configured" on its first
     * statement. See issue #101.
     */
    private val connected: StateFlow<Boolean> =
        (credentialStore?.accountFlow?.map { it != null }
            ?: flowOf(false))
            .stateIn(
                viewModelScope,
                SharingStarted.Eagerly,
                credentialStore?.accountFlow?.value != null,
            )

    /**
     * True only when the library is empty AND an account is connected — the
     * one situation where the empty-state "Restore in-progress books" prompt
     * is worth surfacing (reconnected on a new/wiped device).
     */
    val canRestore: StateFlow<Boolean> =
        combine(rows, connected) { r, conn -> conn && r != null && r.isEmpty() }
            .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5000), false)

    private val _restoreRunning = kotlinx.coroutines.flow.MutableStateFlow(false)
    val restoreRunning: StateFlow<Boolean> = _restoreRunning.asStateFlow()

    private val _restoreProgress =
        kotlinx.coroutines.flow.MutableStateFlow<io.theficos.ereader.domain.restore.RestoreProgress?>(null)
    val restoreProgress: StateFlow<io.theficos.ereader.domain.restore.RestoreProgress?> =
        _restoreProgress.asStateFlow()

    fun restoreInProgressBooks() {
        val restore = restoreInProgress ?: return
        if (_restoreRunning.value) return
        _restoreRunning.value = true
        viewModelScope.launch {
            try {
                _events.tryEmit(
                    LibraryEvent.RestoreFinished(
                        restore { done, total ->
                            _restoreProgress.value =
                                io.theficos.ereader.domain.restore.RestoreProgress(done, total)
                        },
                    ),
                )
            } catch (t: Throwable) {
                _events.tryEmit(LibraryEvent.RestoreFailed(t.message ?: t.javaClass.simpleName))
            } finally {
                _restoreRunning.value = false
                _restoreProgress.value = null
            }
        }
    }

    fun delete(document: Document) {
        viewModelScope.launch { docs.delete(document) }
    }

    fun markAbandoned(document: Document) {
        viewModelScope.launch { progress.markAbandoned(document.id, nowMillis()) }
    }

    fun unmarkAbandoned(document: Document) {
        viewModelScope.launch { progress.unmarkAbandoned(document.id, nowMillis()) }
    }

    /**
     * Returns true on success, false on failure (a [LibraryEvent.RestartFailed]
     * is also emitted). Suspends until the push completes; intended to be
     * launched from a coroutine.
     */
    suspend fun restart(document: Document, alsoDeleteFile: Boolean): Boolean {
        progress.resetForDocument(document.id, now = nowMillis())
        val pushed = syncOrchestrator.runOnce()
        return when (pushed) {
            is SyncResult.Success -> {
                if (alsoDeleteFile) docs.delete(document)
                true
            }
            else -> {
                _events.tryEmit(LibraryEvent.RestartFailed)
                false
            }
        }
    }

    /**
     * Fire-and-forget wrapper for the UI. Schedules a WorkManager retry on
     * failure so the dirty row eventually drains.
     */
    fun restartFromUi(document: Document, alsoDeleteFile: Boolean, context: Context) {
        viewModelScope.launch {
            if (!restart(document, alsoDeleteFile)) {
                syncEnqueuer(context)
            }
        }
    }

    private fun applySort(list: List<LibraryRow>, by: LibrarySort): List<LibraryRow> = when (by) {
        LibrarySort.RECENTLY_READ -> list.sortedWith(
            compareByDescending<LibraryRow> { it.progressUpdatedAt }
                .thenBy { it.shown.title.lowercase() }
        )
        LibrarySort.RECENTLY_ADDED -> list.sortedByDescending { it.document.id }
        LibrarySort.TITLE -> list.sortedBy { it.shown.title.lowercase() }
        LibrarySort.AUTHOR -> list.sortedWith(
            compareBy<LibraryRow> { it.shown.author?.lowercase() ?: "￿" }
                .thenBy { it.shown.title.lowercase() }
        )
    }
}

/**
 * [hiddenCount] is how many books the filters left out, so the screen can tell
 * "every book is filtered out" from an empty library and keep the filter menu
 * reachable.
 */
data class LibraryShelf(
    val books: List<LibraryRow>,
    val hiddenCount: Int,
)

/**
 * [document] is the book as stored, for every action on it; [shown] is how the shelf draws it,
 * with the [found] details and cover, if any, over the book's own.
 */
data class LibraryRow(
    val document: Document,
    val percent: Double,
    val progressUpdatedAt: Long,
    val finishedAt: Long? = null,
    val abandonedAt: Long? = null,
    val found: BookDetails? = null,
) {
    val shown: Document = document.shownWith(found)
}
