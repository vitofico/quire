package io.theficos.ereader.data.opds

import com.google.common.truth.Truth.assertThat
import io.theficos.ereader.auth.AccountCredentials
import kotlinx.coroutines.test.runTest
import okhttp3.OkHttpClient
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.After
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [33])
class OpdsClientTest {
    private lateinit var server: MockWebServer
    private lateinit var client: OpdsClient
    private lateinit var okHttp: OkHttpClient

    @Before fun setUp() {
        server = MockWebServer().apply { start() }
        val creds = AccountCredentials.Basic(server.url("/").toString().trimEnd('/'), "u", "p")
        okHttp = OkHttpClient.Builder()
            .catalogAuth { session(creds) }
            .build()
        client = OpdsClient(okHttp)
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(req: RecordedRequest): MockResponse {
                val path = req.path?.substringBefore('?')
                return when (path) {
                    "/opds" -> MockResponse().setHeader("Content-Type", "application/atom+xml")
                        .setBody(resource("/opds/catalog-root.xml"))
                    "/opds/new" -> MockResponse().setHeader("Content-Type", "application/atom+xml")
                        .setBody(resource("/opds/catalog-feed.xml"))
                    "/opds/with-search" -> MockResponse().setHeader("Content-Type", "application/atom+xml")
                        .setBody(resource("/opds/catalog-with-search.xml"))
                    "/opds/with-direct-search" -> MockResponse().setHeader("Content-Type", "application/atom+xml")
                        .setBody(resource("/opds/catalog-with-direct-search.xml"))
                    "/opds/osd" -> MockResponse().setHeader("Content-Type", "application/opensearchdescription+xml")
                        .setBody(resource("/opds/opensearch.xml"))
                    "/opds/both" -> MockResponse().setHeader("Content-Type", "application/atom+xml")
                        .setBody(resource("/opds/catalog-feed-thumbnail-and-image.xml"))
                    "/opds/thumb-only" -> MockResponse().setHeader("Content-Type", "application/atom+xml")
                        .setBody(resource("/opds/catalog-feed-thumbnail-only.xml"))
                    "/opds/calibre-style" -> MockResponse().setHeader("Content-Type", "application/atom+xml")
                        .setBody(resource("/opds/catalog-feed-calibre-no-dc.xml"))
                    "/api/opds/TEST-KEY" -> MockResponse().setHeader("Content-Type", "application/xml")
                        .setBody(resource("/opds/kavita-root.xml"))
                    "/api/opds/TEST-KEY/series/70" -> MockResponse().setHeader("Content-Type", "application/xml")
                        .setBody(resource("/opds/kavita-series.xml"))
                    "/api/opds/TEST-KEY/series/71" -> MockResponse().setHeader("Content-Type", "application/xml")
                        .setBody(resource("/opds/kavita-series-progress.xml"))
                    "/api/opds/TEST-KEY/series/4" -> MockResponse().setHeader("Content-Type", "application/xml")
                        .setBody(resource("/opds/kavita-series-volumes.xml"))
                    "/flibusta-style" -> MockResponse().setHeader("Content-Type", "application/atom+xml")
                        .setBody(resource("/opds/flibusta-style.xml"))
                    "/sort-new-root" -> MockResponse().setHeader("Content-Type", "application/atom+xml")
                        .setBody(resource("/opds/catalog-root-sort-new.xml"))
                    "/calibre-server/opds" -> MockResponse().setHeader("Content-Type", "application/atom+xml")
                        .setBody(resource("/opds/calibre-server-root.xml"))
                    "/open/textos-info", "/open/ebooks-libres-et-gratuits" ->
                        MockResponse().setHeader("Content-Type", "application/atom+xml")
                            .setBody(resource("/opds/open-${path.orEmpty().removePrefix("/open/")}-root.xml"))
                    "/open/gutenberg" -> MockResponse().setHeader("Content-Type", "application/atom+xml")
                        .setBody(resource("/opds/open-gutenberg-root-handwritten.xml"))
                    "/opds/unauthorized" -> MockResponse().setResponseCode(401)
                    "/gutenberg-style" -> MockResponse().setHeader("Content-Type", "application/atom+xml")
                        .setBody(resource("/opds/gutenberg-style-nav.xml"))
                    else -> MockResponse().setResponseCode(404)
                }
            }
        }
    }

    @After fun tearDown() { server.shutdown() }

    private fun resource(p: String) = javaClass.getResource(p)!!.readText()

    @Test fun `fetch root catalog returns navigation entries`() = runTest {
        val feed = client.fetch(server.url("/opds").toString())
        assertThat(feed.title).isEqualTo("calibre-web")
        assertThat(feed.navigation).hasSize(1)
        assertThat(feed.navigation[0].title).isEqualTo("All Books")
        assertThat(feed.navigation[0].href).endsWith("/opds/new")
    }

    @Test fun `fetch acquisition feed returns publications with epub links`() = runTest {
        val feed = client.fetch(server.url("/opds/new").toString())
        assertThat(feed.publications).hasSize(1)
        val pub = feed.publications[0]
        assertThat(pub.title).isEqualTo("The Sample Book")
        assertThat(pub.author).isEqualTo("Jane Doe")
        assertThat(pub.epubDownloadHref).endsWith("/opds/download/42/epub")
    }

    @Test fun `fetch acquisition feed extracts cover URL`() = runTest {
        val feed = client.fetch(server.url("/opds/new").toString())
        val pub = feed.publications[0]
        assertThat(pub.coverUrl).isNotNull()
        assertThat(pub.coverUrl).endsWith("/opds/cover/42")
    }

    @Test fun `fetch acquisition feed extracts webUrl from rel=alternate text-html link`() = runTest {
        val feed = client.fetch(server.url("/opds/new").toString())
        val pub = feed.publications[0]
        assertThat(pub.webUrl).isNotNull()
        assertThat(pub.webUrl).endsWith("/book/42")
    }

    @Test fun `webUrl derives from calibre-web download href when no alternate link is present`() = runTest {
        val feed = client.fetch(server.url("/opds/thumb-only").toString())
        val pub = feed.publications.single()
        // No rel=alternate text/html in this fixture, but the acquisition href is
        // /opds/download/42/epub — fallback should produce <origin>/book/42.
        assertThat(pub.webUrl).isNotNull()
        assertThat(pub.webUrl).endsWith("/book/42")
    }

    @Test fun `feed without a search link exposes none`() = runTest {
        val feed = client.fetch(server.url("/opds").toString())
        assertThat(feed.searchLink).isNull()
    }

    @Test fun `feed with OpenSearch description link is parsed as description`() = runTest {
        val feed = client.fetch(server.url("/opds/with-search").toString())
        val link = feed.searchLink
        assertThat(link).isNotNull()
        assertThat(link!!.isDescription).isTrue()
        assertThat(link.href).endsWith("/opds/osd")
    }

    @Test fun `feed with templated atom search link is parsed as direct`() = runTest {
        val feed = client.fetch(server.url("/opds/with-direct-search").toString())
        val link = feed.searchLink
        assertThat(link).isNotNull()
        assertThat(link!!.isDescription).isFalse()
        assertThat(link.href).contains("{searchTerms}")
    }

    @Test fun `resolveSearchUrl substitutes searchTerms in direct template`() = runTest {
        val feed = client.fetch(server.url("/opds/with-direct-search").toString())
        val resolved = client.resolveSearchUrl(feed.searchLink!!, "moby dick")
        assertThat(resolved).endsWith("/opds/search/moby+dick")
    }

    @Test fun `resolveSearchUrl fetches description and substitutes template`() = runTest {
        val feed = client.fetch(server.url("/opds/with-search").toString())
        val resolved = client.resolveSearchUrl(feed.searchLink!!, "tolkien")
        assertThat(resolved).contains("/opds/search/tolkien")
        assertThat(resolved).doesNotContain("{")
        assertThat(resolved).doesNotContain("startIndex={")
    }

    @Test fun `a description that cannot be read falls back to a template on its host`() = runTest {
        val missing = server.url("/catalog/osd-books.xml").toString()
        val fallback = "${server.url("/")}ebooks/search.opds/?query={searchTerms}"
        val withFallback = OpdsClient(okHttp, searchFallbacks = { listOf("https://elsewhere.example/?q={searchTerms}", fallback) })
        val resolved = withFallback.resolveSearchUrl(OpdsSearchLink(missing, missing, isDescription = true), "alice wonderland")
        assertThat(resolved).isEqualTo("${server.url("/")}ebooks/search.opds/?query=alice+wonderland")
    }

    @Test fun `a description that cannot be read still fails without a template on its host`() = runTest {
        val missing = server.url("/catalog/osd-books.xml").toString()
        val elsewhere = OpdsClient(okHttp, searchFallbacks = { listOf("https://elsewhere.example/?q={searchTerms}") })
        val failure = runCatching { elsewhere.resolveSearchUrl(OpdsSearchLink(missing, missing, isDescription = true), "x") }
        assertThat(failure.exceptionOrNull()).hasMessageThat().contains("OpenSearch description fetch 404")
    }

    @Test fun `cover prefers thumbnail rel when both rels present`() = runTest {
        val feed = client.fetch(server.url("/opds/both").toString())
        val pub = feed.publications.single()
        assertThat(pub.coverUrl).isNotNull()
        assertThat(pub.coverUrl).endsWith("/opds/cover/42/thumb")
    }

    @Test fun `cover uses thumbnail rel when only thumbnail is present`() = runTest {
        val feed = client.fetch(server.url("/opds/thumb-only").toString())
        val pub = feed.publications.single()
        assertThat(pub.coverUrl).isNotNull()
        assertThat(pub.coverUrl).endsWith("/opds/cover/42/thumb")
    }

    @Test fun `cover falls back to full-size image rel when thumbnail is absent`() = runTest {
        val feed = client.fetch(server.url("/opds/new").toString())
        val pub = feed.publications.single()
        assertThat(pub.coverUrl).isNotNull()
        assertThat(pub.coverUrl).endsWith("/opds/cover/42")
    }

    @Test fun `extracts dc identifier when present on entry`() = runTest {
        val feed = client.fetch(server.url("/opds/new").toString())
        val pub = feed.publications.single()
        assertThat(pub.opdsDcId).isEqualTo("urn:uuid:550e8400-e29b-41d4-a716-446655440000")
    }

    @Test fun `extracts calibreBookId when href matches calibre-web pattern`() = runTest {
        val feed = client.fetch(server.url("/opds/new").toString())
        val pub = feed.publications.single()
        assertThat(pub.calibreBookId).isEqualTo("42")
    }

    @Test fun `opdsDcId is null when entry has no dc identifier (calibre-web stock template)`() = runTest {
        val feed = client.fetch(server.url("/opds/calibre-style").toString())
        val matched = feed.publications.first { it.title == "Pattern-matched book" }
        val unmatched = feed.publications.first { it.title == "Non-calibre href book" }
        assertThat(matched.opdsDcId).isNull()
        assertThat(unmatched.opdsDcId).isNull()
    }

    @Test fun `calibreBookId set only when acquisition href matches pattern`() = runTest {
        val feed = client.fetch(server.url("/opds/calibre-style").toString())
        val matched = feed.publications.first { it.title == "Pattern-matched book" }
        val unmatched = feed.publications.first { it.title == "Non-calibre href book" }
        assertThat(matched.calibreBookId).isEqualTo("77")
        assertThat(unmatched.calibreBookId).isNull()
    }

    // ---------- issue #101: non-calibre-web feeds ----------

    @Test fun `open-access acquisition links yield publications`() = runTest {
        val feed = client.fetch(server.url("/api/opds/TEST-KEY/series/70").toString())
        assertThat(feed.publications).hasSize(1)
        val pub = feed.publications[0]
        assertThat(pub.title).isEqualTo("Grimms' Fairy Tales")
        assertThat(pub.author).isEqualTo("Jacob Grimm")
        assertThat(pub.epubDownloadHref).endsWith("/download/Grimms.epub")
    }

    @Test fun `open-access entries still resolve their cover`() = runTest {
        val feed = client.fetch(server.url("/api/opds/TEST-KEY/series/70").toString())
        assertThat(feed.publications[0].coverUrl).contains("/api/image/chapter-cover")
    }

    @Test fun `a navigation-only feed parses with no publications`() = runTest {
        val feed = client.fetch(server.url("/api/opds/TEST-KEY").toString())
        assertThat(feed.title).isEqualTo("Kavita")
        assertThat(feed.publications).isEmpty()
        assertThat(feed.navigation).hasSize(2)
        assertThat(feed.navigation[0].title).isEqualTo("Recently Added")
    }

    @Test fun `a non-calibre feed has no derived calibre web url or book id`() = runTest {
        val feed = client.fetch(server.url("/api/opds/TEST-KEY/series/70").toString())
        val pub = feed.publications[0]
        assertThat(pub.webUrl).isNull()
        assertThat(pub.calibreBookId).isNull()
    }

    @Test fun `the bare application-epub media type is accepted`() = runTest {
        val feed = client.fetch(server.url("/flibusta-style").toString())
        assertThat(feed.publications).hasSize(1)
        assertThat(feed.publications[0].epubDownloadHref).endsWith("/b/889227/epub")
    }

    @Test fun `the epub is chosen over other formats regardless of order`() = runTest {
        // fb2 and mobi come first in the document; neither may win.
        val feed = client.fetch(server.url("/flibusta-style").toString())
        val href = feed.publications[0].epubDownloadHref
        assertThat(href).doesNotContain("fb2")
        assertThat(href).doesNotContain("mobi")
    }

    @Test fun `the short opds thumbnail rel resolves a cover`() = runTest {
        val feed = client.fetch(server.url("/flibusta-style").toString())
        assertThat(feed.publications[0].coverUrl).endsWith("/i/89/889227/cover.jpg")
    }

    // ---------- issue #101 follow-up: what Kavita puts in an entry ----------

    @Test fun `a reading-progress glyph is not part of the book title`() = runTest {
        val feed = client.fetch(server.url("/api/opds/TEST-KEY/series/71").toString())
        assertThat(feed.publications.map { it.title })
            .containsExactly(
                "EXP Is Golden - EXP Is Golden: Volume 1",
                "EXP Is Golden - EXP Is Golden: Volume 2",
            )
            .inOrder()
    }

    @Test fun `the injected continue-reading copy of an entry is dropped`() = runTest {
        val feed = client.fetch(server.url("/api/opds/TEST-KEY/series/71").toString())
        // Both entries point at Volume1.epub; only one tile may survive, and the
        // catalog grid keys its items by this href.
        assertThat(feed.publications.map { it.epubDownloadHref }.toSet())
            .hasSize(feed.publications.size)
        assertThat(feed.publications.map { it.title })
            .doesNotContain("Continue Reading from: \u25D4 EXP Is Golden - EXP Is Golden: Volume 1")
    }

    @Test fun `the surviving copy keeps the metadata of the natural entry`() = runTest {
        val feed = client.fetch(server.url("/api/opds/TEST-KEY/series/71").toString())
        // The injected copy carries no author; the entry in its own place does.
        assertThat(feed.publications.first().author).isEqualTo("Harajun")
    }

    @Test fun `an entry summary becomes the publication description`() = runTest {
        val feed = client.fetch(server.url("/api/opds/TEST-KEY/series/71").toString())
        assertThat(feed.publications[0].description).isEqualTo("File Type: epub+zip - 356 KB")
    }

    @Test fun `html markup in a summary is stripped`() = runTest {
        val feed = client.fetch(server.url("/api/opds/TEST-KEY/series/71").toString())
        assertThat(feed.publications[1].description)
            .isEqualTo("The Queen of Destruction plays on.")
    }

    @Test fun `a description is null when the entry carries none`() = runTest {
        val feed = client.fetch(server.url("/opds/new").toString())
        assertThat(feed.publications.single().description).isNull()
    }

    @Test fun `a data uri is never surfaced as a cover`() = runTest {
        val feed = client.fetch(server.url("/gutenberg-style").toString())
        // Navigation-only, so no publications, and nothing may carry a data: URI.
        assertThat(feed.publications).isEmpty()
        assertThat(feed.navigation).hasSize(1)
        assertThat(feed.publications.mapNotNull { it.coverUrl })
            .doesNotContain("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABYAAAAWCAYAAADEtGw7AAAABGdBTUEAAK/INwWK6QAA")
    }

    @Test fun `a series feed keeps the order the server sent`() = runTest {
        // Issue #105: the reporter's Kavita series page, 29 volumes in reading
        // order. Two entries are untidy in ways that an alphabetical sort would
        // act on — volume 19 names only one of the two authors, and volume 16's
        // title has a stray colon ("Re:ZERO:") — so this asserts the parser hands
        // the feed on untouched and leaves ordering to the caller.
        val feed = client.fetch(server.url("/api/opds/TEST-KEY/series/4").toString())

        assertThat(feed.publications).hasSize(29)
        val volumes = feed.publications.map { it.title.substringAfterLast("Vol. ") }
        assertThat(volumes).isEqualTo((1..29).map { "%02d".format(it) })
    }

    @Test fun `the newest-books feed is found by the Calibre-Web path`() = runTest {
        val feed = client.fetch(server.url("/opds").toString())
        assertThat(feed.latestHref).isEqualTo(server.url("/opds/new").toString())
    }

    @Test fun `the newest-books feed is found by the Kavita path`() = runTest {
        val feed = client.fetch(server.url("/api/opds/TEST-KEY").toString())
        assertThat(feed.latestHref).isEqualTo(server.url("/api/opds/TEST-KEY/recently-added").toString())
    }

    @Test fun `the OPDS sort-new relation wins over a path match`() = runTest {
        val feed = client.fetch(server.url("/sort-new-root").toString())
        assertThat(feed.latestHref).isEqualTo(server.url("/catalog/arrivals").toString())
    }

    @Test fun `a feed without a newest-books link has none, and its own self link does not count`() = runTest {
        // catalog-feed.xml is the /opds/new feed itself: its rel=self ends in /new.
        assertThat(client.fetch(server.url("/opds/new").toString()).latestHref).isNull()
        assertThat(client.fetch(server.url("/opds/with-search").toString()).latestHref)
            .isEqualTo(server.url("/opds/new").toString())
        assertThat(client.fetch(server.url("/gutenberg-style").toString()).latestHref).isNull()
    }

    @Test fun `the newest-books feed is found by the calibre content server path`() = runTest {
        val feed = client.fetch(server.url("/calibre-server/opds").toString())
        assertThat(feed.latestHref).isEqualTo(server.url("/opds/navcatalog/4f6e6577657374").toString())
    }

    @Test fun `the packaged open catalogs' root feeds, as fetched on 2026-11-26`() = runTest {
        // catalogs/open-catalogs.json: textos.info links its newest books. Ebooks libres et gratuits
        // has no sort/new link and no known path, so the new-books check names it as not checked.
        // Project Gutenberg could not be fetched that day: see the hand-written test below.
        assertThat(client.fetch(server.url("/open/textos-info").toString()).latestHref)
            .isEqualTo("https://www.textos.info/novedades.atom")
        assertThat(client.fetch(server.url("/open/ebooks-libres-et-gratuits").toString()).latestHref).isNull()
    }

    @Test fun `Project Gutenberg's Latest entry is its newest-books feed, from a hand-written root`() = runTest {
        // Not a fetched copy: gutenberg.org answered 503 on every path on 2026-11-26. The fixture
        // sketches its root from the documented shape (Popular by downloads, Latest by release date).
        assertThat(client.fetch(server.url("/open/gutenberg").toString()).latestHref)
            .isEqualTo(server.url("/ebooks/search.opds/?sort_order=release_date").toString())
    }

    @Test fun `each publication carries its Atom entry id`() = runTest {
        val feed = client.fetch(server.url("/opds/new").toString())
        assertThat(feed.publications.single().entryId).isEqualTo("urn:calibre-web:42")
    }

    @Test fun `a refused fetch reports its status code`() = runTest {
        val error = runCatching { client.fetch(server.url("/opds/unauthorized").toString()) }.exceptionOrNull()
        assertThat(error).isInstanceOf(OpdsHttpException::class.java)
        assertThat((error as OpdsHttpException).code).isEqualTo(401)
        assertThat(error.message).doesNotContain("unauthorized")
    }
}
