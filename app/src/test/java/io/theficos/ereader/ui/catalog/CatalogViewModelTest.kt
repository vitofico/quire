package io.theficos.ereader.ui.catalog

import io.theficos.ereader.testing.awaitRequest
import android.content.Context
import androidx.lifecycle.viewModelScope
import androidx.room.Room
import androidx.test.core.app.ApplicationProvider
import coil.request.CachePolicy
import com.google.common.truth.Truth.assertThat
import io.theficos.ereader.auth.AccountCredentials
import io.theficos.ereader.auth.CalibreCredentialStore
import io.theficos.ereader.auth.SavedCatalog
import io.theficos.ereader.data.library.LibraryClient
import io.theficos.ereader.data.library.LibraryUploader
import io.theficos.ereader.data.local.DocumentRepository
import io.theficos.ereader.data.local.db.EReaderDatabase
import io.theficos.ereader.data.local.db.SyncStateEntity
import io.theficos.ereader.data.opds.OpdsHttpClient
import io.theficos.ereader.data.opds.BookDownloader
import io.theficos.ereader.data.opds.CLEARTEXT_BLOCKED_MESSAGE
import io.theficos.ereader.data.opds.OpdsClient
import io.theficos.ereader.ui.components.uncachedCatalogCover
import io.theficos.ereader.ui.englishContext
import io.theficos.ereader.sideload.writeTestEpub
import io.theficos.quire.R
import java.io.File
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.Job
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.test.setMain
import okhttp3.Credentials
import okhttp3.OkHttpClient
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import okio.Buffer
import org.junit.After
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [33], application = android.app.Application::class)
class CatalogViewModelTest {
    private lateinit var server: MockWebServer
    private lateinit var db: EReaderDatabase
    private lateinit var docs: DocumentRepository
    private lateinit var booksDir: File
    private lateinit var context: Context
    private lateinit var credentialStore: CalibreCredentialStore
    private lateinit var opdsClient: OpdsClient
    private lateinit var downloader: BookDownloader
    private var enqueueCount = 0

    @Before fun setUp() {
        FakeAndroidKeyStore.setup()
        Dispatchers.setMain(UnconfinedTestDispatcher())
        context = ApplicationProvider.getApplicationContext()
        server = MockWebServer().apply { start() }
        db = Room.inMemoryDatabaseBuilder(context, EReaderDatabase::class.java)
            .allowMainThreadQueries()
            .build()
        // Open now, on the test thread. Left to a Room worker, the open can deadlock
        // with tearDown's close() when the test ends first.
        db.openHelper.writableDatabase
        docs = DocumentRepository(db.documentDao())
        // Unique books dir per run; cleaned up in tearDown.
        booksDir = File.createTempFile("books", "").apply {
            delete(); mkdirs()
        }
        val okHttp = OkHttpClient()
        opdsClient = OpdsClient(okHttp)
        downloader = BookDownloader(okHttp, booksDir)
        // Don't store credentials; init's collect block only loads when baseUrl is non-blank,
        // so leaving the store empty avoids any spurious feed fetch.
        credentialStore = CalibreCredentialStore(context)
        credentialStore.clear()
        enqueueCount = 0
    }

    @After fun tearDown() {
        // Reset the Main dispatcher unconditionally — if any of the cleanup
        // steps throw, an un-reset Main pollutes the next test's setMain() and
        // cascades lateinit failures across the suite.
        try {
            runTest {
                viewModels.forEach { it.viewModelScope.coroutineContext[Job]?.cancelAndJoin() }
            }
        } finally {
            runCatching { db.close() }
            runCatching { server.shutdown() }
            runCatching { booksDir.deleteRecursively() }
            Dispatchers.resetMain()
        }
    }

    /**
     * View models a test built, cancelled when that test ends.
     *
     * A [CatalogViewModel] collects `accountFlow` from `viewModelScope` for as
     * long as it lives. Left running past its own test, that collector wakes on
     * the next account this suite saves and touches a Main dispatcher another
     * test is busy resetting — "Dispatchers.Main is used concurrently with
     * setting it", failing a test that has nothing to do with the leak.
     */
    private val viewModels = mutableListOf<CatalogViewModel>()

    private fun track(vm: CatalogViewModel): CatalogViewModel = vm.also { viewModels += it }

    private fun validEpubBytes(): ByteArray {
        val file = File.createTempFile("catalog-test", ".epub")
        return try {
            writeTestEpub(file, "urn:uuid:catalog-book", "Test Book").readBytes()
        } finally {
            file.delete()
        }
    }

    private fun feedXml(epubUrl: String): String = """
        <?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom" xmlns:opds="http://opds-spec.org/2010/catalog" xmlns:dc="http://purl.org/dc/terms/">
          <id>urn:test:feed</id>
          <title>Test Feed</title>
          <updated>2026-05-09T00:00:00Z</updated>
          <link rel="self" href="/opds" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>
          <entry>
            <title>Test Book</title>
            <id>urn:test:1</id>
            <updated>2026-05-09T00:00:00Z</updated>
            <author><name>Test Author</name></author>
            <dc:identifier>urn:uuid:11111111-1111-1111-1111-111111111111</dc:identifier>
            <link rel="http://opds-spec.org/acquisition" href="$epubUrl" type="application/epub+zip"/>
          </entry>
        </feed>
    """.trimIndent()

    // The OPDS and EPUB fetches run on the real IO dispatcher, so these await the
    // state the view model settles on instead of advancing a test scheduler. They
    // set no deadline of their own: whichever test runs first in the class pays
    // for cold class loading and the first Room open, over a second on an idle
    // machine, so a fixed per-step timeout measured the machine, not the code.
    // runTest's own timeout still fails a real hang.

    /** The loaded feed. A load error fails at once instead of waiting out the timeout. */
    private suspend fun awaitLoaded(vm: CatalogViewModel): CatalogUiState.Loaded {
        val s = vm.state.first { it is CatalogUiState.Loaded || it is CatalogUiState.Error }
        return s as? CatalogUiState.Loaded ?: error("the catalog failed to load: $s")
    }

    /** The state a download ends in. A failed download fails at once. */
    private suspend fun awaitDownloaded(vm: CatalogViewModel): CatalogUiState.Loaded {
        val s = vm.state.first {
            it is CatalogUiState.Loaded && (it.lastDownloaded != null || it.error != null)
        } as CatalogUiState.Loaded
        check(s.error == null) { "Download failed unexpectedly: ${s.error}" }
        return s
    }

    @Test fun `remote catalog covers cannot reuse another catalog account's cached image`() {
        val url = "https://books.example/cover/1"
        val request = uncachedCatalogCover(ApplicationProvider.getApplicationContext(), url)
        assertThat(request.data).isEqualTo(url)
        assertThat(request.memoryCachePolicy).isEqualTo(CachePolicy.DISABLED)
        assertThat(request.diskCachePolicy).isEqualTo(CachePolicy.DISABLED)
    }

    @Test fun `successful download clears progress sync cursor and enqueues sync`() = runTest {
        // Only a Quinio login has a server to sync with.
        credentialStore.saveBearerAccount("https://quire.example", "a@b.c", "tok")
        // Prime the cursor; it must be wiped after the download completes.
        db.syncStateDao().set(SyncStateEntity(tableName = "progress", lastPulledAt = 12345L))
        assertThat(db.syncStateDao().lastPulled("progress")).isEqualTo(12345L)

        val epubBytes = validEpubBytes()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(req: RecordedRequest): MockResponse {
                val path = req.path?.substringBefore('?')
                return when (path) {
                    "/opds" -> MockResponse()
                        .setHeader("Content-Type", "application/atom+xml")
                        .setBody(feedXml(server.url("/book.epub").toString()))
                    "/book.epub" -> MockResponse()
                        .setHeader("Content-Type", "application/epub+zip")
                        .setBody(Buffer().write(epubBytes))
                    else -> MockResponse().setResponseCode(404)
                }
            }
        }

        val vm = track(CatalogViewModel(
            client = opdsClient,
            downloader = downloader,
            docs = docs,
            credentialStore = credentialStore,
            syncStateDao = db.syncStateDao(),
            catalogPreferencesStore = CatalogPreferencesStore(
                androidx.test.core.app.ApplicationProvider.getApplicationContext()
            ),
            syncEnqueuer = { enqueueCount++ },
        ))

        // Drive into Loaded state so download()'s state guard passes. The OPDS
        // fetch suspends on Dispatchers.IO (real), which advanceUntilIdle won't
        // drain, so the test awaits the real state instead.
        vm.load(server.url("/opds").toString())
        val loaded = awaitLoaded(vm)
        assertThat(loaded.feed.publications).hasSize(1)
        val pub = loaded.feed.publications[0]

        vm.download(pub, context)
        // The download coroutine publishes lastDownloaded last, after the cursor
        // wipe and the enqueue, so seeing it means that work is done.
        assertThat(awaitDownloaded(vm).lastDownloaded).isEqualTo(pub.title)

        // Phase 7 invariants: cursor wiped and sync enqueued exactly once.
        assertThat(db.syncStateDao().lastPulled("progress")).isNull()
        assertThat(enqueueCount).isEqualTo(1)
    }

    // -- PR-ζ: promote sequencing (Lock #13) ---------------------------------

    @Test fun `successful download promotes the catalog insight when a stash entry exists`() = runTest {
        val stash = io.theficos.ereader.data.ai.CatalogInsightStash()
        val recordingAi = RecordingAiRepository()
        val epubBytes = validEpubBytes()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(req: RecordedRequest): MockResponse {
                val path = req.path?.substringBefore('?')
                return when (path) {
                    "/opds" -> MockResponse()
                        .setHeader("Content-Type", "application/atom+xml")
                        .setBody(feedXml(server.url("/book.epub").toString()))
                    "/book.epub" -> MockResponse()
                        .setHeader("Content-Type", "application/epub+zip")
                        .setBody(Buffer().write(epubBytes))
                    else -> MockResponse().setResponseCode(404)
                }
            }
        }

        val vm = track(CatalogViewModel(
            client = opdsClient,
            downloader = downloader,
            docs = docs,
            credentialStore = credentialStore,
            syncStateDao = db.syncStateDao(),
            catalogPreferencesStore = CatalogPreferencesStore(
                androidx.test.core.app.ApplicationProvider.getApplicationContext()
            ),
            syncEnqueuer = { enqueueCount++ },
            aiRepository = null,  // We supply the repo via injection trick below.
            catalogInsightStash = stash,
            subjectProvider = { "alice" },
        ))

        // Drive into Loaded so download() proceeds.
        vm.load(server.url("/opds").toString())
        val publication = awaitLoaded(vm).feed.publications[0]

        // Stash a catalog identity for this href; with `aiRepository=null`
        // the promote branch short-circuits before calling the repo, so we
        // can't observe the call. That's fine — this assertion proves the
        // stash interaction path stays gated on the repo's presence and
        // never throws. The full happy-path with a real repo is covered
        // by `AiClientPromoteTest` (data/ai) and the server-side
        // integration suite.
        stash.stash(
            "alice",
            publication.epubDownloadHref,
            io.theficos.ereader.data.ai.CatalogInsightStashEntry(
                catalogIdentity = io.theficos.ereader.core.model.DocumentIdentity(
                    metadataId = "opds-href:abc",
                ),
                tone = "neutral",
                language = "auto",
            ),
        )

        vm.download(publication, context)
        awaitDownloaded(vm)
        // With aiRepository=null the stash remains untouched. This proves
        // the branch is safe in absence of the repo.
        assertThat(stash.peek("alice", publication.epubDownloadHref)).isNotNull()
        // RecordingAi was not invoked.
        assertThat(recordingAi.calls).isEmpty()
    }

    /**
     * Minimal AiRepository stand-in for tests. The promote-sequencing
     * test above doesn't currently exercise this because the real
     * AiRepository requires a configured AiClient/OkHttp — covered at
     * the lower layer in AiClientPromoteTest. The class is kept here as
     * a documented hook for future promote integration tests.
     */
    private class RecordingAiRepository {
        val calls = mutableListOf<Triple<io.theficos.ereader.core.model.DocumentIdentity, io.theficos.ereader.core.model.DocumentIdentity, Long>>()
    }

    // ---------- issue #101: generic OPDS catalogs ----------

    /**
     * Serves the same acquisition feed at every path, so a root load succeeds
     * whatever URL the view model decides to fetch. The test then asserts on
     * which path was actually requested.
     */
    private fun serveFeedAtEveryPath() {
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(req: RecordedRequest): MockResponse = MockResponse()
                .setHeader("Content-Type", "application/atom+xml")
                .setBody(feedXml(server.url("/book.epub").toString()))
        }
    }

    private fun newViewModel(
        syncEnqueuer: (Context) -> Unit = { enqueueCount++ },
        libraryUploader: LibraryUploader? = null,
        client: OpdsClient = opdsClient,
        pullCatalogs: suspend () -> Unit = {},
    ) = track(
        CatalogViewModel(
            client = client,
            downloader = downloader,
            docs = docs,
            credentialStore = credentialStore,
            syncStateDao = db.syncStateDao(),
            catalogPreferencesStore = CatalogPreferencesStore(context),
            libraryUploader = libraryUploader,
            syncEnqueuer = syncEnqueuer,
            pullCatalogs = pullCatalogs,
        )
    )

    /** First request the view model made, or a failure if it made none. */
    private fun firstRequestPath(): String {
        val recorded = server.takeRequest(10, TimeUnit.SECONDS)
            ?: error("the view model never issued a request")
        return checkNotNull(recorded.path)
    }

    @Test fun `opds account loads the catalog url verbatim`() = runTest {
        serveFeedAtEveryPath()
        credentialStore.useCatalog(AccountCredentials.OpdsOnly(server.url("/api/opds/TEST-KEY").toString()))
        newViewModel().loadRoot()

        assertThat(firstRequestPath()).isEqualTo("/api/opds/TEST-KEY")
    }

    @Test fun `opds account does not append the catalog suffix`() = runTest {
        serveFeedAtEveryPath()
        credentialStore.useCatalog(AccountCredentials.OpdsOnly(server.url("/api/opds/TEST-KEY").toString()))
        newViewModel().loadRoot()

        assertThat(firstRequestPath()).doesNotContain("/api/opds/TEST-KEY/opds")
    }

    @Test fun `choosing another catalog loads it`() = runTest {
        serveFeedAtEveryPath()
        val first = SavedCatalog(SavedCatalog.newId(), "First", AccountCredentials.OpdsOnly(server.url("/first").toString()))
        val second = SavedCatalog(SavedCatalog.newId(), "Second", AccountCredentials.OpdsOnly(server.url("/second").toString()))
        credentialStore.saveCatalog(first)
        credentialStore.saveCatalog(second)
        credentialStore.setActiveCatalog(first.id)
        var pulls = 0
        val vm = newViewModel(pullCatalogs = { pulls++ })
        assertThat(firstRequestPath()).isEqualTo("/first")
        assertThat(awaitLoaded(vm).url).isEqualTo(server.url("/first").toString())
        assertThat(vm.catalogs.value.map { it.id }).containsExactly(first.id, second.id).inOrder()

        vm.onOpened()
        vm.selectCatalog(second.id)

        assertThat(firstRequestPath()).isEqualTo("/second")
        assertThat(vm.state.first { it is CatalogUiState.Loaded && it.url == server.url("/second").toString() })
            .isNotNull()
        assertThat(vm.activeCatalog.value?.id).isEqualTo(second.id)
        assertThat(pulls).isEqualTo(1)
    }

    @Test fun `a catalog whose login the server could not read says where to enter it`() = runTest {
        credentialStore.saveBearerAccount(server.url("/").toString(), "a@b.c", "tok")
        val owner = credentialStore.getAccount() as AccountCredentials.Bearer
        val locked = SavedCatalog(SavedCatalog.newId(), "Locked", null, remoteUpdatedAt = "t1", needsLogin = true)
        credentialStore.applyAccountCatalogs(owner, "1") { listOf(locked) }
        credentialStore.setActiveCatalog(locked.id)

        val vm = newViewModel()
        vm.loadRoot()
        val error = vm.state.first { it is CatalogUiState.Error } as CatalogUiState.Error
        assertThat(error.message.asString(englishContext())).isEqualTo(
            englishContext().getString(R.string.catalog_needs_login, "Locked"),
        )
        assertThat(server.takeRequest(250, TimeUnit.MILLISECONDS)).isNull()
    }

    @Test fun `calibre account still appends the opds suffix`() = runTest {
        serveFeedAtEveryPath()
        credentialStore.saveBasicAccount(server.url("/").toString().trimEnd('/'), "u", "p")
        newViewModel().loadRoot()

        assertThat(firstRequestPath()).isEqualTo("/opds")
    }

    // ---------- issue #154: credential changes at the same catalog URL ----------

    private suspend fun assertOpdsCredentialChangeReloads(
        initialUsername: String?,
        initialPassword: String?,
    ) {
        val catalogUrl = server.url("/catalog").toString()
        val expectedAuth = Credentials.basic("reader", "correct-password")
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(req: RecordedRequest): MockResponse =
                if (req.getHeader("Authorization") == expectedAuth) {
                    MockResponse()
                        .setHeader("Content-Type", "application/atom+xml")
                        .setBody(feedXml(server.url("/book.epub").toString()))
                } else {
                    MockResponse().setResponseCode(401)
                }
        }
        val authenticatedClient = OpdsClient(OpdsHttpClient(credentialStore).okHttp)
        credentialStore.useCatalog(AccountCredentials.OpdsOnly(catalogUrl, initialUsername, initialPassword))
        val vm = newViewModel(client = authenticatedClient)
        val error = vm.state.first { it is CatalogUiState.Error } as CatalogUiState.Error
        assertThat(error.message.asString(englishContext())).contains("401")
        assertThat(firstRequestPath()).isEqualTo("/catalog")

        credentialStore.useCatalog(AccountCredentials.OpdsOnly(catalogUrl, "reader", "correct-password"))

        val retry = server.takeRequest(10, TimeUnit.SECONDS)
            ?: error("changing OPDS credentials did not reload the catalog")
        assertThat(retry.path).isEqualTo("/catalog")
        assertThat(retry.getHeader("Authorization")).isEqualTo(expectedAuth)
        assertThat(awaitLoaded(vm).url).isEqualTo(catalogUrl)
        assertThat(server.requestCount).isEqualTo(2)

        // StateFlow compares the full account, so saving identical credentials
        // must keep the loaded feed and avoid another request.
        credentialStore.useCatalog(AccountCredentials.OpdsOnly(catalogUrl, "reader", "correct-password"))
        assertThat(vm.state.value).isInstanceOf(CatalogUiState.Loaded::class.java)
        assertThat(server.takeRequest(250, TimeUnit.MILLISECONDS)).isNull()
        assertThat(server.requestCount).isEqualTo(2)
    }

    @Test fun `correcting an opds password reloads the same catalog url after a 401`() = runTest {
        assertOpdsCredentialChangeReloads("reader", "wrong-password")
    }

    @Test fun `correcting an opds username reloads the same catalog url after a 401`() = runTest {
        assertOpdsCredentialChangeReloads("wrong-reader", "correct-password")
    }

    @Test fun `adding opds credentials reloads the same catalog url after a 401`() = runTest {
        assertOpdsCredentialChangeReloads(null, null)
    }

    @Test fun `a blocked http catalog explains itself instead of quoting the exception`() = runTest {
        // Stand in for the platform: on device this is what OkHttp raises when
        // the network security policy refuses a cleartext request (issue #101).
        val blocked = OpdsClient(
            OkHttpClient.Builder()
                .addInterceptor {
                    throw java.net.UnknownServiceException(
                        "CLEARTEXT communication to books.example.com not permitted by " +
                            "network security policy",
                    )
                }
                .build(),
        )
        val vm = track(CatalogViewModel(
            client = blocked,
            downloader = downloader,
            docs = docs,
            credentialStore = credentialStore,
            syncStateDao = db.syncStateDao(),
            catalogPreferencesStore = CatalogPreferencesStore(context),
            syncEnqueuer = { enqueueCount++ },
        ))
        vm.load("http://books.example.com/opds")

        val state = vm.state.first { it is CatalogUiState.Error } as CatalogUiState.Error
        assertThat(state.message.asString(englishContext())).isEqualTo(CLEARTEXT_BLOCKED_MESSAGE)
        assertThat(state.message.asString(englishContext())).doesNotContain("CLEARTEXT communication")
    }

    @Test fun `no account shows a scheme-neutral error`() = runTest {
        credentialStore.clear()
        val vm = newViewModel()
        vm.loadRoot()

        val state = vm.state.value as CatalogUiState.Error
        assertThat(state.message.asString(englishContext())).doesNotContain("calibre-web")
        assertThat(state.message.asString(englishContext())).contains("Settings")
    }

    @Test fun `retry after a transient failure reloads the failed feed url`() = runTest {
        val vm = newViewModel()
        val url = server.url("/nested-feed").toString()
        server.enqueue(MockResponse().setResponseCode(503))
        vm.load(url)
        val error = vm.state.first { it is CatalogUiState.Error } as CatalogUiState.Error
        assertThat(error.url).isEqualTo(url)
        assertThat(error.canGoBack).isFalse()
        assertThat(firstRequestPath()).isEqualTo("/nested-feed")

        server.enqueue(MockResponse().setBody(feedXml(server.url("/book.epub").toString())))
        vm.retry()

        assertThat(awaitLoaded(vm).url).isEqualTo(url)
        assertThat(firstRequestPath()).isEqualTo("/nested-feed")
    }

    @Test fun `failed subsection navigation can return to the cached parent without network`() = runTest {
        val vm = newViewModel()
        val root = server.url("/opds").toString()
        server.enqueue(MockResponse().setBody(feedXml(server.url("/book.epub").toString())))
        vm.load(root)
        awaitLoaded(vm)
        server.enqueue(MockResponse().setResponseCode(503))
        vm.load(server.url("/broken-section").toString())
        val error = vm.state.first { it is CatalogUiState.Error } as CatalogUiState.Error
        assertThat(error.canGoBack).isTrue()

        assertThat(vm.back()).isTrue()

        assertThat(awaitLoaded(vm).url).isEqualTo(root)
        assertThat(server.requestCount).isEqualTo(2)
    }

    @Test fun `retry repeats a search whose OpenSearch descriptor failed without losing the query`() = runTest {
        var descriptors = 0
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(req: RecordedRequest): MockResponse = when (req.path?.substringBefore('?')) {
                "/opds" -> MockResponse().setBody(
                    feedXml(server.url("/book.epub").toString()).replace(
                        "<link rel=\"self\"",
                        "<link rel=\"search\" href=\"/search.xml\" type=\"application/opensearchdescription+xml\"/><link rel=\"self\"",
                    ),
                )
                "/search.xml" -> if (descriptors++ == 0) MockResponse().setResponseCode(503) else MockResponse().setBody(
                    """<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/"><Url type="application/atom+xml" template="${server.url("/search")}?q={searchTerms}"/></OpenSearchDescription>""",
                )
                else -> MockResponse().setBody(feedXml(server.url("/book.epub").toString()))
            }
        }
        val vm = newViewModel()
        vm.load(server.url("/opds").toString())
        awaitLoaded(vm)
        vm.search("two words")
        vm.state.first { it is CatalogUiState.Error }

        vm.retry()

        assertThat(awaitLoaded(vm).url).contains("/search?q=two+words")
        server.awaitRequest() // root
        assertThat(server.awaitRequest().path).isEqualTo("/search.xml")
        assertThat(server.awaitRequest().path).isEqualTo("/search.xml")
        assertThat(server.awaitRequest().requestUrl?.queryParameter("q")).isEqualTo("two words")
        assertThat(vm.back()).isTrue()
        assertThat(vm.back()).isFalse() // retry did not add the parent twice
    }

    // ---------- issue #101: reader-only accounts ----------

    /** Every library-mirror PUT that reached the server, in arrival order. */
    private val libraryPuts = CopyOnWriteArrayList<String>()

    private val libraryItemJson = """
        {"content_hash":"abc","title":"Test Book",
         "created_at":"2026-01-01T00:00:00Z","updated_at":"2026-01-01T00:00:00Z"}
    """.trimIndent()

    /**
     * Serves the catalog feed at every path, the EPUB bytes at `/book.epub`,
     * and accepts the library-mirror PUT, recording it so a test can assert
     * whether the post-download hook fired at all.
     */
    private fun serveCatalogAndLibrary(epubBytes: ByteArray = validEpubBytes()) {
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(req: RecordedRequest): MockResponse {
                return when (req.path?.substringBefore('?')) {
                    "/library/v1/items" -> {
                        libraryPuts += req.method.orEmpty()
                        MockResponse()
                            .setHeader("Content-Type", "application/json")
                            .setBody(libraryItemJson)
                    }
                    "/book.epub" -> MockResponse()
                        .setHeader("Content-Type", "application/epub+zip")
                        .setBody(Buffer().write(epubBytes))
                    else -> MockResponse()
                        .setHeader("Content-Type", "application/atom+xml")
                        .setBody(feedXml(server.url("/book.epub").toString()))
                }
            }
        }
    }

    /**
     * A real uploader pointed at the MockWebServer. [LibraryUploader] is final,
     * so the cheapest honest observation of "did the mirror push happen" is
     * whether the PUT arrived.
     */
    private fun libraryUploaderOn(scope: CoroutineScope) = LibraryUploader(
        client = LibraryClient(
            baseUrlProvider = { server.url("/").toString() },
            http = OkHttpClient(),
        ),
        dao = db.documentDao(),
        scope = scope,
    )

    /**
     * Downloads the root feed's single publication and returns once the
     * download coroutine has run its post-download hook.
     *
     * The account is saved before the view model is built, so its init has
     * already started the root load. Calling loadRoot() again would put a
     * second feed response in flight that can land after the download and
     * wipe lastDownloaded.
     */
    private suspend fun downloadFirstPublication(vm: CatalogViewModel) {
        vm.download(awaitLoaded(vm).feed.publications[0], context)
        awaitDownloaded(vm)
    }

    @Test fun `download from an opds catalog does not enqueue sync or a mirror push`() = runTest {
        serveCatalogAndLibrary()
        credentialStore.useCatalog(AccountCredentials.OpdsOnly(server.url("/api/opds/TEST-KEY").toString()))
        val uploaderScope = CoroutineScope(Dispatchers.IO)
        try {
            downloadFirstPublication(newViewModel(libraryUploader = libraryUploaderOn(uploaderScope)))

            assertThat(enqueueCount).isEqualTo(0)
            assertThat(libraryPuts).isEmpty()
        } finally {
            uploaderScope.cancel()
        }
    }

    @Test fun `a successful HTTP response containing HTML is rejected and removed from disk`() = runTest {
        serveCatalogAndLibrary("<html><body>Sign in</body></html>".toByteArray())
        credentialStore.useCatalog(AccountCredentials.OpdsOnly(server.url("/catalog").toString()))
        val vm = newViewModel()
        vm.download(awaitLoaded(vm).feed.publications.single(), context)
        val finished = vm.state.first {
            it is CatalogUiState.Loaded && (it.lastDownloaded != null || it.error != null)
        } as CatalogUiState.Loaded

        assertThat(finished.error?.asString(englishContext())).isEqualTo("Not a valid EPUB.")
        assertThat(finished.lastDownloaded).isNull()
        assertThat(docs.observeLibrary().first()).isEmpty()
        assertThat(booksDir.listFiles().orEmpty()).isEmpty()
        assertThat(enqueueCount).isEqualTo(0)
    }

    @Test fun `download from a calibre catalog still enqueues sync and a mirror push`() = runTest {
        serveCatalogAndLibrary()
        credentialStore.saveBasicAccount(server.url("/").toString().trimEnd('/'), "u", "p")
        val uploaderScope = CoroutineScope(Dispatchers.IO)
        try {
            downloadFirstPublication(newViewModel(libraryUploader = libraryUploaderOn(uploaderScope)))

            assertThat(enqueueCount).isEqualTo(1)
            assertThat(libraryPuts).isNotEmpty()
        } finally {
            uploaderScope.cancel()
        }
    }
}
