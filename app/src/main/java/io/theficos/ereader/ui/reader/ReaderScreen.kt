package io.theficos.ereader.ui.reader

import android.app.Activity
import android.content.Context
import android.os.Build
import android.view.View
import android.view.ViewGroup
import android.view.Window
import android.view.WindowManager
import android.view.accessibility.AccessibilityManager
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.displayCutout
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.systemBars
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.TextButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.res.dimensionResource
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.IntSize
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.fragment.app.FragmentActivity
import androidx.fragment.app.FragmentContainerView
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.lifecycleScope
import io.theficos.ereader.MainActivity
import io.theficos.ereader.data.sync.SyncEnqueuer
import io.theficos.ereader.core.model.Highlight
import io.theficos.ereader.reader.ReaderPreferences
import io.theficos.ereader.reader.ReaderHighlightSession
import io.theficos.ereader.reader.ReaderHighlightNavigator
import io.theficos.ereader.reader.declareReaderFonts
import io.theficos.ereader.reader.toEpubPreferences
import io.theficos.ereader.ui.components.QuireLoading
import io.theficos.ereader.ui.components.rememberSaveEpubAs
import io.theficos.ereader.ui.uiText
import io.theficos.ereader.ui.theme.AppTheme
import io.theficos.quire.R
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import org.readium.r2.navigator.epub.EpubNavigatorFactory
import org.readium.r2.navigator.epub.EpubNavigatorFragment
import org.readium.r2.shared.publication.Locator
import org.readium.r2.shared.publication.Publication

/**
 * [detailsSheet] is the book-details sheet, supplied by the caller so the reader doesn't build
 * view models of its own; it is shown over the open book rather than navigated to, because
 * leaving this screen tears the Readium fragment down and reloads the book.
 */
@Composable
fun ReaderScreen(
    viewModel: ReaderViewModel,
    appTheme: AppTheme,
    onClose: () -> Unit,
    highlightsAreNew: Boolean,
    onHighlightsOpened: () -> Unit,
    detailsSheet: @Composable (onDismiss: () -> Unit) -> Unit,
    discussion: HighlightsDiscussionViewModel,
) {
    val preferences by viewModel.preferences.collectAsState()
    val state by viewModel.state.collectAsState()
    // The wait belongs to the app. Once the publication opens, its page colours own the chrome,
    // sheets and background behind the system bars, so nothing app-coloured frames the book.
    val colors = if (state is ReaderUiState.Open) {
        appTheme.readerColors(preferences.theme)
    } else MaterialTheme.colorScheme
    MaterialTheme(colorScheme = colors) {
        Surface(Modifier.fillMaxSize()) {
            ReaderScreenContent(viewModel, onClose, highlightsAreNew, onHighlightsOpened, detailsSheet, discussion)
        }
    }
}

@Composable
private fun ReaderScreenContent(
    viewModel: ReaderViewModel,
    onClose: () -> Unit,
    highlightsAreNew: Boolean,
    onHighlightsOpened: () -> Unit,
    detailsSheet: @Composable (onDismiss: () -> Unit) -> Unit,
    discussion: HighlightsDiscussionViewModel,
) {
    val state by viewModel.state.collectAsState()
    val preferences by viewModel.preferences.collectAsState()
    val discussLimits by discussion.limits.collectAsState()
    val discussionState by discussion.state.collectAsState()
    val chromeVisible by viewModel.chromeVisible.collectAsState()
    val chromeAutoHides by viewModel.chromeAutoHides.collectAsState()
    val liveLocator by viewModel.currentLocator.collectAsState()
    val positions by viewModel.positions.collectAsState()
    val highlights by viewModel.highlighting.items.collectAsState()
    val highlightMode by viewModel.highlighting.mode.collectAsState()
    val highlightEditor by viewModel.highlighting.editor.collectAsState()
    val highlightBusy by viewModel.highlighting.busy.collectAsState()
    val highlightError by viewModel.highlighting.error.collectAsState()
    val notice by viewModel.highlighting.notice.collectAsState()
    val highlightsVisible by viewModel.highlightsVisible.collectAsState()
    val highlightsLoading by viewModel.highlighting.loading.collectAsState()
    val highlightsLoadError by viewModel.highlighting.loadError.collectAsState()
    val jumpingHighlight by viewModel.jumpingHighlight.collectAsState()
    val highlightJumpError by viewModel.highlightJumpError.collectAsState()
    val highlightPositionUncertain by viewModel.highlightPositionUncertain.collectAsState()
    var selectionController by remember { mutableStateOf<ReaderSelectionController?>(null) }
    var selectionActive by remember { mutableStateOf(false) }
    val snackbar = remember { SnackbarHostState() }
    val saveEpubAs = rememberSaveEpubAs(snackbar)
    var dragPercent by remember { mutableStateOf<Double?>(null) }
    var dragPreview by remember { mutableStateOf<Locator?>(null) }
    val isDragging = dragPercent != null
    var showFontSheet by remember { mutableStateOf(false) }
    var showDetails by remember { mutableStateOf(false) }
    var showReadingPause by rememberSaveable { mutableStateOf(false) }
    val memory by viewModel.memory.collectAsState()
    val memoryError by viewModel.memoryError.collectAsState()
    val memoryReady by viewModel.memoryReady.collectAsState()
    val memoryBusy by viewModel.memoryBusy.collectAsState()
    val memoryScope by viewModel.memoryScope.collectAsState()
    val anchorRecovery by viewModel.anchorRecovery.collectAsState()

    val context = LocalContext.current
    LaunchedEffect(notice) {
        notice?.let { message ->
            snackbar.showSnackbar(message.asString(context))
            viewModel.highlighting.clearNotice(message)
        }
    }
    val lifecycleOwner = LocalLifecycleOwner.current
    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_PAUSE -> SyncEnqueuer.enqueue(context, expedited = true)
                // Reading time counts only while the book is in front of the reader.
                Lifecycle.Event.ON_START -> viewModel.onReaderStarted()
                Lifecycle.Event.ON_STOP -> viewModel.onReaderStopped()
                else -> Unit
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose {
            lifecycleOwner.lifecycle.removeObserver(observer)
            viewModel.onReaderStopped()
        }
    }

    val activity = LocalContext.current as Activity
    DisposableEffect(activity) {
        activity.window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        onDispose {
            activity.window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
    }

    val mainActivity = LocalContext.current as MainActivity
    DisposableEffect(mainActivity) {
        mainActivity.onBeforeReaderConfigChange = { viewModel.beginViewportResize() }
        onDispose { mainActivity.onBeforeReaderConfigChange = null }
    }

    // Reveal the system bars the instant the user leaves the reader (top-bar back button
    // or system/predictive back), before the pop animation starts. Immersive reading hides
    // them, which drops WindowInsets.systemBars to zero; if they're only re-shown when the
    // reader finishes disposing at the END of the pop, the incoming screen's Scaffold
    // re-pads the moment they reappear — a visible resize/jump. Showing them up-front lets
    // the insets settle while the destination is still fading in.
    val readerView = LocalView.current
    val insetsController = remember(activity.window, readerView) {
        WindowCompat.getInsetsController(activity.window, readerView)
    }
    val leaveReader: () -> Unit = {
        insetsController.show(WindowInsetsCompat.Type.systemBars())
        onClose()
    }
    val handleBack: () -> Unit = {
        when {
            highlightsVisible -> if (highlightPositionUncertain) leaveReader() else viewModel.closeHighlights()
            highlightEditor != null -> viewModel.highlighting.dismissEditor()
            selectionActive -> selectionController?.dismissSelection()
            highlightMode -> viewModel.finishHighlightMode()
            else -> leaveReader()
        }
    }
    BackHandler { handleBack() }

    LaunchedEffect(Unit) { viewModel.load() }

    val bookOpen = state is ReaderUiState.Open
    LaunchedEffect(chromeVisible, chromeAutoHides, bookOpen, isDragging, showFontSheet, showDetails, showReadingPause, highlightMode, selectionActive, highlightEditor, highlightsVisible) {
        // Only the reveal on opening the book hides itself (see chromeAutoHides), and its clock
        // starts once the book has opened: a book that takes seconds to parse otherwise lost its
        // bars before its first page appeared. Nor while a sheet is open (bars would
        // slide out from under the modal), nor while a screen reader is exploring (immersive also
        // hides the OS navigation bar, which a TalkBack user cannot re-summon on a 2.5s timer).
        val touchExploring = (context.getSystemService(Context.ACCESSIBILITY_SERVICE)
            as? AccessibilityManager)?.isTouchExplorationEnabled == true
        if (chromeVisible && chromeAutoHides && bookOpen && !isDragging && !showFontSheet && !showDetails && !showReadingPause &&
            !touchExploring && !highlightMode && !selectionActive && highlightEditor == null && !highlightsVisible
        ) {
            delay(2_500)
            viewModel.setChromeVisible(false)
        }
    }

    Box(Modifier.fillMaxSize()) {
        when (val s = state) {
            ReaderUiState.Loading -> QuireLoading(Modifier.align(Alignment.Center))
            is ReaderUiState.Error -> Text(s.message.asString(), Modifier.align(Alignment.Center))
            is ReaderUiState.Open -> {
                // Scoped to the Open state so Loading/Error keep normal, themed system bars.
                ImmersiveWindowEffects(
                    immersive = preferences.immersiveReading,
                    lightBars = !preferences.theme.isDark,
                    chromeVisible = chromeVisible,
                    onBeforeResize = viewModel::beginViewportResize,
                    onResizeSettled = viewModel::completeViewportResize,
                    onExit = viewModel::clearPendingResize,
                )

                // Last measured size of the reader content. Every change is reported to the
                // view model, which re-anchors the reading position across it whatever caused
                // it — see ReaderViewModel.onViewportChanged. This is keyed on the size so a
                // resize arriving in several steps (an inset animation, say) restarts the wait
                // instead of completing mid-flight. Readium's onPageChanged re-anchors as it
                // re-paginates; this has the last word, once the size has stopped moving and
                // the WebView's page grid is final.
                var viewport by remember { mutableStateOf(IntSize.Zero) }
                LaunchedEffect(viewport) {
                    if (viewport != IntSize.Zero) {
                        delay(RESIZE_SETTLE_MS)
                        viewModel.completeViewportResize()
                    }
                }

                // The app is edge-to-edge (MainActivity). Immersive reading uses that full
                // bleed: content draws behind the (hidden) bars and the chrome self-insets.
                // With immersive off, the reader behaves like any normal screen — inset the
                // whole subtree (content + chrome) clear of the opaque system bars. Toggling
                // this padding is what resizes the WebView on an immersive flip; the
                // re-anchor machinery in ImmersiveWindowEffects handles that.
                val immersive = preferences.immersiveReading
                Box(
                    modifier = Modifier
                        .fillMaxSize()
                        .then(
                            if (immersive) Modifier
                            else Modifier.windowInsetsPadding(WindowInsets.systemBars),
                        ),
                ) {
                    ReaderPageArea(
                        // Immersive draws the page into the display cutout, so the text has to be
                        // held clear of the camera itself. With immersive off the subtree above
                        // has already been padded by the system bars, which in portrait cover the
                        // cutout — windowInsetsPadding subtracts what an ancestor consumed, so
                        // this resolves to nothing there rather than insetting the page twice.
                        insets = WindowInsets.displayCutout,
                        verticalMargin = dimensionResource(R.dimen.reader_vertical_margin),
                        background = Color(preferences.theme.pageBackground),
                        onViewportChanged = { size ->
                            viewport = size
                            viewModel.onViewportChanged(size.width, size.height)
                        },
                    ) {
                        ReaderContent(
                            publication = s.publication,
                            initialLocator = viewModel.recreationLocator() ?: s.initialLocator,
                            preferences = preferences,
                            onLocator = viewModel::publishLocator,
                            onNavigatorReady = viewModel::bindNavigator,
                            onHighlightNavigatorReady = viewModel::bindHighlightNavigator,
                            onPrev = viewModel::pageBackward,
                            onNext = viewModel::pageForward,
                            onScrollGesture = viewModel::recognizeReadingGesture,
                            onToggleChrome = viewModel::toggleChrome,
                            chromeVisible = chromeVisible,
                            onPageLoaded = viewModel::reanchorViewport,
                            onPreferencesApplied = viewModel::onPreferencesApplied,
                            highlights = highlights,
                            highlightMode = highlightMode,
                            onHighlightSelected = viewModel.highlighting::select,
                            onHighlightActivated = viewModel.highlighting::edit,
                            onSelectionChanged = { selectionActive = it },
                            onControllerReady = {
                                selectionController = it
                                if (it == null) selectionActive = false
                            },
                            onMessage = { viewModel.highlighting.notify(uiText(it)) },
                            bookTitle = s.document.title,
                            bookAuthor = s.document.author,
                        )
                    }

                    ReaderTopBar(
                        visible = chromeVisible || highlightMode,
                        title = s.document.title,
                        onBack = handleBack,
                        onDetails = { showDetails = true },
                        onSaveEpub = { saveEpubAs(s.document) },
                        onHighlights = {
                            selectionController?.dismissSelection()
                            viewModel.openHighlights()
                            onHighlightsOpened()
                        },
                        highlightsAreNew = highlightsAreNew,
                        onTypeSettings = { showFontSheet = true },
                        onReadingPause = {
                            selectionController?.dismissSelection()
                            if (viewModel.finishHighlightMode()) showReadingPause = true
                        },
                        hasMemory = memory != null,
                        highlightMode = highlightMode,
                        onHighlightMode = {
                            if (highlightMode) viewModel.finishHighlightMode() else viewModel.startHighlightMode()
                        },
                        modifier = Modifier.align(Alignment.TopCenter),
                        edgeToEdge = immersive,
                    )
                    val positionsList = positions
                    val locationTotal = positionsList?.size?.takeIf { it > 0 }
                    val locationIndex = dragPercent?.let { p ->
                        locationTotal?.let { total ->
                            (p.coerceIn(0.0, 1.0) * (total - 1)).toInt().coerceIn(0, total - 1) + 1
                        }
                    }
                    ReaderBottomBar(
                        visible = chromeVisible,
                        chapterTitle = dragPreview?.title
                            ?: liveLocator?.title
                            ?: s.initialLocator?.title,
                        percent = dragPreview?.locations?.let { it.totalProgression ?: it.progression }
                            ?: liveLocator?.locations?.let { it.totalProgression ?: it.progression }
                            ?: s.savedProgress?.percent ?: 0.0,
                        enabled = positionsList?.isNotEmpty() == true,
                        isDragging = isDragging,
                        locationIndex = locationIndex,
                        locationTotal = locationTotal,
                        onSeekChange = { p ->
                            dragPercent = p
                            dragPreview = viewModel.previewLocator(p)
                        },
                        onSeekFinished = {
                            dragPercent?.let { viewModel.seek(it) }
                            dragPercent = null
                            dragPreview = null
                        },
                        modifier = Modifier.align(Alignment.BottomCenter),
                        edgeToEdge = immersive,
                    )

                    if (showReadingPause) {
                        ReadingPauseSheet(
                            memory = memory,
                            busy = memoryBusy,
                            accountScope = memoryScope,
                            canReturn = viewModel.memoryLocator() != null,
                            canSave = liveLocator != null && memoryReady,
                            error = memoryError,
                            stoppingPoint = stoppingPoint(s.publication, liveLocator, positions),
                            onSave = viewModel::saveMemory,
                            onReturn = { viewModel.returnToMemory(); showReadingPause = false },
                            onRemove = viewModel::removeMemory,
                            onDismiss = { showReadingPause = false },
                        )
                    }
                    if (showFontSheet) {
                        FontSettingsSheet(
                            prefs = preferences,
                            onChange = { next -> viewModel.updatePreferences(next) },
                            onDismiss = { showFontSheet = false },
                        )
                    }
                    if (showDetails) {
                        detailsSheet { showDetails = false }
                    }
                    highlightEditor?.let { editor ->
                        HighlightEditorSheet(
                            editor = editor,
                            busy = highlightBusy,
                            error = highlightError,
                            onSave = viewModel.highlighting::save,
                            onRemove = viewModel.highlighting::remove,
                            onDismiss = viewModel.highlighting::dismissEditor,
                        )
                    }
                    if (highlightsVisible) {
                        Dialog(
                            onDismissRequest = handleBack,
                            properties = DialogProperties(usePlatformDefaultWidth = false, decorFitsSystemWindows = false),
                        ) {
                            HighlightsScreen(
                                bookTitle = s.document.title,
                                items = remember(highlights, s.publication, highlightPositionUncertain) {
                                    highlightListItems(highlights, s.publication.readingOrder).map {
                                        if (highlightPositionUncertain) it.copy(canJump = false) else it
                                    }
                                },
                                isLoading = highlightsLoading,
                                jumpingId = jumpingHighlight,
                                error = highlightJumpError ?: highlightsLoadError,
                                onHighlightClick = viewModel::jumpToHighlight,
                                onBack = handleBack,
                                onRetry = if (highlightJumpError == null && highlightsLoadError != null) viewModel.highlighting::reload else null,
                                selectLimit = discussLimits?.maxHighlights,
                                onThinkThrough = discussion::open,
                            )
                        }
                    }
                    if (discussionState.open) {
                        // Over the highlights, like them, so the book stays open underneath.
                        Dialog(
                            onDismissRequest = discussion::close,
                            properties = DialogProperties(usePlatformDefaultWidth = false, decorFitsSystemWindows = false),
                        ) {
                            HighlightsDiscussionScreen(discussion)
                        }
                    }
                }
            }
        }
        SnackbarHost(snackbar, Modifier.align(Alignment.BottomCenter).padding(horizontal = 16.dp))
    }
    if (anchorRecovery) {
        AlertDialog(
            onDismissRequest = { },
            title = { Text(stringResource(R.string.reader_restore_title)) },
            text = { Text(stringResource(R.string.reader_restore_body)) },
            confirmButton = {
                TextButton(onClick = viewModel::retryViewportRestore) { Text(stringResource(R.string.common_retry)) }
            },
            dismissButton = {
                TextButton(onClick = leaveReader) { Text(stringResource(R.string.reader_restore_close)) }
            },
        )
    }

}

/**
 * The page: the area a Readium column is laid out in, and the strip of margin around it.
 *
 * Quinio owns the reader's insets (see `shouldApplyInsetsPadding` below), which means it owns the
 * page's margins too. Turning Readium's inset padding off to stop it re-paginating the chapter
 * under the reader (issue #95) also took away the only path that ever applied any vertical
 * padding, so the text ran the full height of the screen and, on a phone with a punch-hole
 * camera, straight under it (issue #97).
 *
 * [insets] is what the page must be held clear of; [verticalMargin] is the breathing room it
 * gets on top of that. [background] paints the whole area, margin included, because the WebView
 * only paints the part it occupies and a strip in some other colour reads as a band around the
 * page rather than as part of it.
 *
 * [onViewportChanged] reports the size of what is left after all of that — the height that
 * decides how much text fits in a column, so it, not the window and not the insets, is the
 * authoritative viewport. Every change is re-anchored across by the view model, whatever caused
 * it (see `ReaderViewModel.onViewportChanged`), which is what lets the page keep its margins
 * without also losing the reader's place when the insets arrive a frame late.
 */
@Composable
internal fun ReaderPageArea(
    insets: WindowInsets,
    verticalMargin: Dp,
    background: Color,
    onViewportChanged: (IntSize) -> Unit,
    content: @Composable () -> Unit,
) {
    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(background)
            .windowInsetsPadding(insets)
            .padding(vertical = verticalMargin)
            .onSizeChanged(onViewportChanged),
    ) {
        content()
    }
}

@Composable
private fun ReaderContent(
    publication: Publication,
    initialLocator: Locator?,
    preferences: ReaderPreferences,
    onLocator: (Locator) -> Unit,
    onNavigatorReady: (EpubNavigatorFragment?) -> Unit,
    onHighlightNavigatorReady: (ReaderHighlightNavigator?) -> Unit,
    onPrev: () -> Unit,
    onNext: () -> Unit,
    onScrollGesture: () -> Unit,
    onToggleChrome: () -> Unit,
    chromeVisible: Boolean,
    onPageLoaded: () -> Unit,
    onPreferencesApplied: () -> Unit,
    highlights: List<Highlight>,
    highlightMode: Boolean,
    onHighlightSelected: (Locator) -> Unit,
    onHighlightActivated: (String) -> Boolean,
    onSelectionChanged: (Boolean) -> Unit,
    onControllerReady: (ReaderSelectionController?) -> Unit,
    onMessage: (Int) -> Unit,
    bookTitle: String,
    bookAuthor: String?,
) {
    val activity = LocalContext.current as FragmentActivity
    val containerId = rememberSaveable { View.generateViewId() }
    val tag = "reader-${publication.metadata.identifier ?: containerId}"
    var fragment by remember { mutableStateOf<EpubNavigatorFragment?>(null) }
    var highlightSession by remember { mutableStateOf<ReaderHighlightSession?>(null) }
    var selection by remember { mutableStateOf<ReaderSelectionController?>(null) }
    val latestMode by rememberUpdatedState(highlightMode)
    val latestHighlights by rememberUpdatedState(highlights)
    val latestSelected by rememberUpdatedState(onHighlightSelected)
    val latestActivated by rememberUpdatedState(onHighlightActivated)
    val latestSelectionChanged by rememberUpdatedState(onSelectionChanged)
    val latestMessage by rememberUpdatedState(onMessage)

    AndroidView(
        // Fills the page area, which is what ReaderPageArea measures as the viewport.
        modifier = Modifier.fillMaxSize(),
        factory = { ctx ->
            ReaderTapDispatcher(ctx).apply {
                layoutParams = ViewGroup.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.MATCH_PARENT,
                )
                addView(
                    FragmentContainerView(ctx).apply {
                        id = containerId
                        layoutParams = ViewGroup.LayoutParams(
                            ViewGroup.LayoutParams.MATCH_PARENT,
                            ViewGroup.LayoutParams.MATCH_PARENT,
                        )
                    }
                )
            }
        },
        update = { wrapper ->
            wrapper.onPrev = onPrev
            wrapper.onNext = onNext
            wrapper.onScrollGesture = onScrollGesture
            wrapper.onToggleChrome = onToggleChrome
            wrapper.chromeVisible = chromeVisible
            wrapper.tapNavigationEnabled = preferences.tapNavigationEnabled
            wrapper.selectionModeEnabled = highlightMode
        },
    )

    DisposableEffect(publication) {
        val fm = activity.supportFragmentManager
        val factory = EpubNavigatorFactory(publication)
        var session: ReaderHighlightSession? = null
        var highlightNavigation: ReaderHighlightNavigator? = null
        val controller = ReaderSelectionController(
            context = activity,
            scope = activity.lifecycleScope,
            navigator = { fragment },
            captureHighlight = { session?.captureSelection() },
            highlightMode = { latestMode },
            onHighlight = { latestSelected(it) },
            onMessage = { latestMessage(it) },
            onSelectionChanged = { latestSelectionChanged(it) },
            bookTitle = bookTitle,
            bookAuthor = bookAuthor,
        )
        // onPageChanged fires after the WebView re-paginates (both on user page turns
        // and on resize-driven re-pagination) — that's the moment the navigator can
        // honor go(anchor) precisely. onPageLoaded fires earlier, when chapter HTML
        // loads, before the WebView has settled its column geometry, so calling
        // go(anchor) there lands at chapter start instead. The VM gates the callback
        // on pendingRotationAnchor so normal page turns are no-ops.
        val paginationListener = object : EpubNavigatorFragment.PaginationListener {
            override fun onPageChanged(pageIndex: Int, totalPages: Int, locator: Locator) {
                onPageLoaded()
                session?.pageReady(locator)
                highlightNavigation?.pageReady(locator)
            }
            override fun onPageLoaded() {}
        }
        fm.fragmentFactory = factory.createFragmentFactory(
            initialLocator = initialLocator,
            initialPreferences = preferences.toEpubPreferences(),
            paginationListener = paginationListener,
            configuration = EpubNavigatorFragment.Configuration(
                selectionActionModeCallback = controller,
                // Quinio owns the reader's insets, so Readium must not also apply them.
                //
                // Left at its default (on), Readium pads its own page container by the
                // system-bar insets whenever they are dispatched to its view. In full-screen
                // reading the bars are hidden and the reader is deliberately full-bleed, so
                // that padding is for bars that aren't there — and it arrived late: the page
                // rendered edge to edge, then the first time the window regained focus the
                // WebView finally re-measured against it and lost ~350px of height. That
                // re-paginated the chapter under the reader, and because the resize happened
                // inside Readium's own view tree, nothing here saw it coming: the post-
                // re-pagination locator was published and written over the saved position, so
                // the reader came back to the wrong page and stayed there (issue #95).
                //
                // With full-screen reading off it was simply double-inset: the whole reader
                // subtree is already padded by WindowInsets.systemBars in ReaderScreen.
                //
                // That listener was also, in practice, the only thing that ever applied the
                // page's vertical margins — Readium bundles them into the same padding pass —
                // so switching it off left the text running edge to edge (issue #97).
                // ReaderPageArea applies both now; don't turn this back on or the page is
                // padded twice, late, and by someone this file can't see.
                shouldApplyInsetsPadding = false,
            ).apply {
                // Without this, every font in the picker but OpenDyslexic renders in the
                // web view's default sans-serif.
                declareReaderFonts()
            },
        )
        val nav = (fm.fragmentFactory.instantiate(
            activity.classLoader,
            EpubNavigatorFragment::class.java.name,
        ) as EpubNavigatorFragment)
        fragment = nav
        session = ReaderHighlightSession(
            context = activity,
            navigator = nav,
            scope = activity.lifecycleScope,
            onActivated = { latestActivated(it) },
            onUnavailable = { latestMessage(R.string.reader_highlights_unavailable) },
        )
        highlightSession = session
        highlightNavigation = ReaderHighlightNavigator(activity, nav, activity.lifecycleScope)
        session?.submit(latestHighlights)
        fm.beginTransaction()
            .replace(containerId, nav, tag)
            .commitNow()
        onNavigatorReady(nav)
        onHighlightNavigatorReady(highlightNavigation)
        selection = controller
        onControllerReady(controller)

        val job = activity.lifecycleScope.launch {
            nav.currentLocator.collect { onLocator(it) }
        }

        onDispose {
            job.cancel()
            controller.close()
            session?.close()
            highlightNavigation?.close()
            onHighlightNavigatorReady(null)
            selection = null
            highlightSession = null
            onControllerReady(null)
            fragment = null
            onNavigatorReady(null)
            fm.beginTransaction()
                .remove(nav)
                .commitNowAllowingStateLoss()
        }
    }

    LaunchedEffect(preferences) {
        fragment?.submitPreferences(preferences.toEpubPreferences())
        onPreferencesApplied()
    }
    LaunchedEffect(highlights, highlightSession) { highlightSession?.submit(highlights) }
    LaunchedEffect(highlightMode, selection) {
        if (highlightMode) selection?.refreshMode() else selection?.dismissSelection()
    }
}

/**
 * How long to wait for Readium to re-paginate after the viewport changed before honouring the
 * anchor anyway. onPageChanged normally gets there first; this only has to cover a resize that
 * didn't re-paginate at all, so that locator publishing is never left suppressed.
 */
private const val RESIZE_SETTLE_MS = 600L

/**
 * Drives immersive full-screen: binds the OS status + navigation bars to the reader
 * chrome. The bars themselves are transparent app-wide (styleSystemBars), so this only
 * touches their icons, visibility and the cutout mode; each is snapshotted once and
 * reverted on exit so the rest of the single-Activity app gets its own back.
 */
@Composable
private fun ImmersiveWindowEffects(
    immersive: Boolean,
    lightBars: Boolean,
    chromeVisible: Boolean,
    onBeforeResize: () -> Unit,
    onResizeSettled: () -> Unit,
    onExit: () -> Unit,
) {
    val view = LocalView.current
    val window = (LocalContext.current as Activity).window
    val controller = remember(window, view) { WindowCompat.getInsetsController(window, view) }

    // Snapshot the pre-reader system-bar state ONCE, so re-runs restore the true originals
    // rather than a previously-applied immersive value.
    val original = remember {
        OriginalBarState(
            lightStatus = controller.isAppearanceLightStatusBars,
            lightNav = controller.isAppearanceLightNavigationBars,
            cutoutMode = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                window.attributes.layoutInDisplayCutoutMode
            } else {
                0
            },
        )
    }

    // Skip arming a viewport resize on the very first application: the fragment is created
    // edge-to-edge from the start, so there's nothing to re-anchor.
    val firstRun = remember { booleanArrayOf(true) }

    // Apply the bar cosmetics whenever immersive flips, and arm the re-anchor BEFORE the
    // recomposition toggles the reader content's systemBars inset (which resizes the
    // WebView) so Readium's drifted emissions are suppressed until onPageChanged (or the
    // fallback below) restores the anchor. Skipped on first run — the fragment is created
    // at the final geometry, so no resize occurs.
    DisposableEffect(immersive) {
        if (!firstRun[0]) onBeforeResize()
        if (immersive) applyImmersive(window, controller) else leaveImmersive(window, controller, original)
        onDispose { }
    }

    // Exit-only cleanup (keyed on Unit so an immersive toggle never triggers it): revert
    // every window mutation so the rest of the single-Activity app keeps normal bars, and
    // clear any resize left armed by a mid-transition teardown.
    DisposableEffect(Unit) {
        onDispose {
            restoreBars(window, controller, original)
            onExit()
        }
    }

    // Re-anchor fallback for a live immersive toggle. onPageChanged normally completes the
    // resize; this guarantees the anchor is honored (and publishing un-suppressed) even if
    // the toggle didn't re-paginate. Idempotent — a no-op once already completed.
    LaunchedEffect(immersive) {
        if (firstRun[0]) {
            firstRun[0] = false
        } else {
            delay(600)
            onResizeSettled()
        }
    }

    // Bar icons suit the page, which the reader paints behind the bars in both modes. Kept
    // separate from the mode effect so a theme change never re-runs the immersive switch.
    LaunchedEffect(lightBars) {
        controller.isAppearanceLightStatusBars = lightBars
        controller.isAppearanceLightNavigationBars = lightBars
    }

    // Bind system-bar visibility to the reader chrome.
    LaunchedEffect(immersive, chromeVisible) {
        if (immersive) {
            if (chromeVisible) {
                controller.show(WindowInsetsCompat.Type.systemBars())
            } else {
                controller.hide(WindowInsetsCompat.Type.systemBars())
            }
        }
    }

    // Re-assert the hidden state when the window regains focus (notification shade, system
    // dialog, or app switch can reset it) so bars don't get stuck visible over the page.
    val lifecycleOwner = LocalLifecycleOwner.current
    DisposableEffect(lifecycleOwner, immersive, chromeVisible) {
        val observer = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_RESUME && immersive && !chromeVisible) {
                controller.hide(WindowInsetsCompat.Type.systemBars())
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }
}

private data class OriginalBarState(
    val lightStatus: Boolean,
    val lightNav: Boolean,
    val cutoutMode: Int,
)

private fun applyImmersive(window: Window, controller: WindowInsetsControllerCompat) {
    // NB: decorFitsSystemWindows is set false once, app-wide, in MainActivity — never
    // toggled here. Toggling it on the shared single-Activity window resized the window
    // on reader exit and showed a visible jump. This only tweaks bar behaviour.
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
        window.attributes = window.attributes.apply {
            layoutInDisplayCutoutMode =
                WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES
        }
    }
    controller.systemBarsBehavior =
        WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
}

/** Back to normal bars while the book stays open; the icons keep following the page. */
private fun leaveImmersive(
    window: Window,
    controller: WindowInsetsControllerCompat,
    original: OriginalBarState,
) {
    // Cutout and visibility only — decorFitsSystemWindows stays false (owned by
    // MainActivity), so this never resizes the window.
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
        window.attributes = window.attributes.apply {
            layoutInDisplayCutoutMode = original.cutoutMode
        }
    }
    controller.show(WindowInsetsCompat.Type.systemBars())
}

/** Hands the bars back to the app as the reader found them. */
private fun restoreBars(
    window: Window,
    controller: WindowInsetsControllerCompat,
    original: OriginalBarState,
) {
    controller.isAppearanceLightStatusBars = original.lightStatus
    controller.isAppearanceLightNavigationBars = original.lightNav
    leaveImmersive(window, controller, original)
}
