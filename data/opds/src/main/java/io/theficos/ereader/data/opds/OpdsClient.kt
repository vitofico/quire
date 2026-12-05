package io.theficos.ereader.data.opds

import kotlin.coroutines.cancellation.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.OkHttpClient
import okhttp3.Request
import org.readium.r2.opds.OPDS1Parser
import org.readium.r2.shared.util.AbsoluteUrl
import java.net.URLEncoder
import org.w3c.dom.Document

/** A catalog answered with a non-success HTTP status. */
class OpdsHttpException(val code: Int, message: String) : IllegalArgumentException(message)

class OpdsClient(
    private val okHttp: OkHttpClient,
    /**
     * Absolute `{searchTerms}` templates to search with when a catalog's own OpenSearch
     * description cannot be read, matched to it by host. Project Gutenberg's feeds link a
     * description that answers 404, so its template comes from `open-catalogs.json`.
     */
    private val searchFallbacks: () -> List<String> = { emptyList() },
) {
    suspend fun fetch(absoluteUrl: String): OpdsFeed = withContext(Dispatchers.IO) {
        val response = okHttp.newCall(Request.Builder().url(absoluteUrl).get().build()).execute()
        response.use {
            if (!it.isSuccessful) throw OpdsHttpException(it.code, "OPDS fetch ${it.code} for ${redactUrl(absoluteUrl)}")
            val bytes = it.body!!.bytes()
            val baseUrl = AbsoluteUrl(absoluteUrl)
                ?: error("Not an absolute URL: ${redactUrl(absoluteUrl)}")
            val parsed = OPDS1Parser.parse(bytes, baseUrl)
            val feed = parsed.feed ?: error("Parsed OPDS payload had no feed")
            // Readium silently drops links whose href contains template chars like `{searchTerms}`,
            // so we always look for rel="search" ourselves from the raw XML.
            val supplemental = parseXmlOrNull(bytes)
            val searchLink = parseSearchLink(supplemental, absoluteUrl)
            // Readium also drops opds:image/thumbnail links unless a sibling opds:image link
            // is present, so we pull cover hrefs from the raw XML and join by acquisition href.
            val coversByEpubHref = parseCoverHrefs(supplemental, absoluteUrl)
            // The `rel=alternate type=text/html` link points at the OPDS server's web detail page
            // (e.g. calibre-web's `/book/{id}`); Readium doesn't surface it, so we read raw XML too.
            val webUrlsByEpubHref = parseWebUrls(supplemental, absoluteUrl)
            // PR7: dc:identifier per entry, used as the opds_dc_id alias hint
            // for the AI catalog-preview lookup. Readium doesn't surface DC
            // elements either.
            val dcIdsByEpubHref = parseDcIdentifiers(supplemental, absoluteUrl)
            // The entry's blurb (`<summary>` / `<content>`). Readium models it
            // as publication metadata that our OpdsPublication doesn't carry,
            // and it is the only book description a reader-only account has.
            val descriptionsByEpubHref = parseDescriptions(supplemental, absoluteUrl)
            OpdsFeed(
                title = feed.metadata.title,
                navigation = feed.navigation.map { link ->
                    OpdsNavigationLink(
                        title = link.title.orEmpty(),
                        href = absolutize(absoluteUrl, link.href.toString()),
                    )
                },
                publications = dedupeByDownloadHref(
                    feed.publications.mapNotNull { pub ->
                        val epubLink = pub.links.firstOrNull { link ->
                            link.rels.any { isAcquisitionRel(it) } &&
                                isEpubMediaType(link.mediaType.toString())
                        } ?: return@mapNotNull null
                        val absoluteEpubHref = absolutize(absoluteUrl, epubLink.href.toString())
                        OpdsPublication(
                            title = cleanEntryTitle(pub.metadata.title.orEmpty()),
                            author = pub.metadata.authors.firstOrNull()?.name,
                            epubDownloadHref = absoluteEpubHref,
                            coverUrl = coversByEpubHref[absoluteEpubHref],
                            description = descriptionsByEpubHref[absoluteEpubHref],
                            webUrl = webUrlsByEpubHref[absoluteEpubHref]
                                ?: deriveCalibreWebDetailUrl(absoluteEpubHref),
                            opdsDcId = dcIdsByEpubHref[absoluteEpubHref],
                            calibreBookId = extractCalibreBookId(absoluteEpubHref),
                            entryId = pub.metadata.identifier?.takeIf { id -> id.isNotBlank() },
                        )
                    },
                ),
                searchLink = searchLink,
                latestHref = parseLatestHref(supplemental, absoluteUrl),
            )
        }
    }

    suspend fun resolveSearchUrl(link: OpdsSearchLink, query: String): String {
        // Substitute {searchTerms} into the raw template *before* absolutising,
        // otherwise URL resolution percent-encodes the braces and the substitution misses.
        val rawTemplate = if (link.isDescription) describedTemplate(link.href) else link.href
        return absolutize(link.baseUrl, applyTemplate(rawTemplate, query))
    }

    private suspend fun describedTemplate(descriptionUrl: String): String =
        try {
            fetchSearchTemplate(descriptionUrl)
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            val host = descriptionUrl.toHttpUrlOrNull()?.host ?: throw e
            searchFallbacks().firstOrNull { it.toHttpUrlOrNull()?.host == host } ?: throw e
        }

    /**
     * Collapse entries that offer the same file, keeping the LAST of each.
     *
     * Kavita injects a "Continue Reading from: …" copy of the chapter you are
     * part-way through at the top of a series feed, pointing at the same
     * acquisition href as the chapter's own entry further down. Two tiles for
     * one book is the mild symptom; the sharp one is that the catalog grid keys
     * its items by that href, and Compose's lazy layouts require item keys to
     * be unique.
     *
     * Last-wins because the duplicate is the injected one: keeping the natural
     * entry preserves both its position in the feed and its undecorated title.
     */
    private fun dedupeByDownloadHref(publications: List<OpdsPublication>): List<OpdsPublication> {
        if (publications.size < 2) return publications
        val byHref = LinkedHashMap<String, OpdsPublication>(publications.size)
        for (pub in publications) {
            // Re-putting an existing key overwrites the value while keeping the
            // ORIGINAL insertion position, which would hold the duplicate at the
            // injected entry's slot. Remove first so it lands in its own place.
            byHref.remove(pub.epubDownloadHref)
            byHref[pub.epubDownloadHref] = pub
        }
        return byHref.values.toList()
    }

    /**
     * Per-entry blurbs, keyed by absolute acquisition href.
     *
     * `<summary>` wins over `<content>`: feeds that carry both put the prose in
     * the summary (Kavita's `<content>` is the literal media type). Markup is
     * stripped because `type="html"` entries arrive as escaped tags, which would
     * otherwise be shown verbatim to the reader.
     */
    private fun parseDescriptions(doc: Document?, feedUrl: String): Map<String, String> {
        if (doc == null) return emptyMap()
        val entries = doc.getElementsByTagNameNS(ATOM_NAMESPACE, "entry")
        val result = mutableMapOf<String, String>()
        for (i in 0 until entries.length) {
            val entry = entries.item(i) as org.w3c.dom.Element
            val links = entry.getElementsByTagNameNS(ATOM_NAMESPACE, "link")
            var epubHref: String? = null
            for (j in 0 until links.length) {
                val el = links.item(j) as org.w3c.dom.Element
                if (isAcquisitionRel(el.getAttribute("rel")) &&
                    isEpubMediaType(el.getAttribute("type"))
                ) {
                    epubHref = el.getAttribute("href").takeIf { it.isNotBlank() }
                    break
                }
            }
            if (epubHref == null) continue
            val text = firstNonBlankChildText(entry, ATOM_NAMESPACE, "summary")
                ?: firstNonBlankChildText(entry, ATOM_NAMESPACE, "content")
                ?: continue
            val plain = stripMarkup(text)
            if (plain.isNotEmpty()) result[absolutize(feedUrl, epubHref)] = plain
        }
        return result
    }

    /** Drop HTML tags and collapse runs of whitespace into single spaces. */
    private fun stripMarkup(raw: String): String =
        raw.replace(HTML_TAG, " ").replace(WHITESPACE_RUN, " ").trim()

    private fun parseCoverHrefs(doc: Document?, feedUrl: String): Map<String, String> {
        if (doc == null) return emptyMap()
        val entries = doc.getElementsByTagNameNS("http://www.w3.org/2005/Atom", "entry")
        val result = mutableMapOf<String, String>()
        for (i in 0 until entries.length) {
            val entry = entries.item(i) as org.w3c.dom.Element
            val links = entry.getElementsByTagNameNS("http://www.w3.org/2005/Atom", "link")
            var epubHref: String? = null
            var thumbnailHref: String? = null
            var imageHref: String? = null
            for (j in 0 until links.length) {
                val el = links.item(j) as org.w3c.dom.Element
                val rel = el.getAttribute("rel")
                val href = el.getAttribute("href").takeIf { it.isNotBlank() } ?: continue
                val type = el.getAttribute("type")
                if (isAcquisitionRel(rel) && isEpubMediaType(type)) {
                    epubHref = href
                } else if (rel == THUMBNAIL_REL || rel == SHORT_THUMBNAIL_REL) {
                    if (isFetchableCoverHref(href)) thumbnailHref = href
                } else if (rel == IMAGE_REL) {
                    if (isFetchableCoverHref(href)) imageHref = href
                }
            }
            val cover = thumbnailHref ?: imageHref
            if (epubHref != null && cover != null) {
                result[absolutize(feedUrl, epubHref)] = absolutize(feedUrl, cover)
            }
        }
        return result
    }

    private fun parseWebUrls(doc: Document?, feedUrl: String): Map<String, String> {
        if (doc == null) return emptyMap()
        val entries = doc.getElementsByTagNameNS("http://www.w3.org/2005/Atom", "entry")
        val result = mutableMapOf<String, String>()
        for (i in 0 until entries.length) {
            val entry = entries.item(i) as org.w3c.dom.Element
            val links = entry.getElementsByTagNameNS("http://www.w3.org/2005/Atom", "link")
            var epubHref: String? = null
            var webHref: String? = null
            for (j in 0 until links.length) {
                val el = links.item(j) as org.w3c.dom.Element
                val rel = el.getAttribute("rel")
                val href = el.getAttribute("href").takeIf { it.isNotBlank() } ?: continue
                val type = el.getAttribute("type")
                when {
                    isAcquisitionRel(rel) && isEpubMediaType(type) -> epubHref = href
                    rel == "alternate" && type == "text/html" -> webHref = href
                }
            }
            if (epubHref != null && webHref != null) {
                result[absolutize(feedUrl, epubHref)] = absolutize(feedUrl, webHref)
            }
        }
        return result
    }

    /**
     * Calibre-web's OPDS feeds don't include a `rel=alternate type=text/html` link, but the
     * epub acquisition href follows the pattern `<origin>/opds/download/<book_id>/<format>`.
     * The web detail page lives at `<origin>/book/<book_id>`. This best-effort derivation
     * lets long-press → "Open in calibre-web" work without a spec-compliant alternate link.
     * Returns null for non-calibre-web feeds (the URL doesn't match the pattern).
     */
    private fun deriveCalibreWebDetailUrl(absoluteEpubHref: String): String? {
        val match = CALIBRE_DOWNLOAD_REGEX.find(absoluteEpubHref) ?: return null
        val bookId = match.groupValues[1]
        val origin = absoluteEpubHref.substring(0, match.range.first)
        return "$origin/book/$bookId"
    }

    /** Extract the numeric book id from a calibre-web acquisition href. Null on non-match. */
    private fun extractCalibreBookId(absoluteEpubHref: String): String? =
        CALIBRE_DOWNLOAD_REGEX.find(absoluteEpubHref)?.groupValues?.get(1)

    /**
     * Walk each Atom entry looking for `<dc:identifier>` (under either the
     * `http://purl.org/dc/terms/` or `http://purl.org/dc/elements/1.1/`
     * namespace). Returns a map keyed by the absolute acquisition href so
     * the caller can join by epubDownloadHref. Entries with no identifier
     * or only blank ones are skipped.
     *
     * Calibre-web's stock OPDS template emits the book uuid in the Atom
     * `<id>`, not in `<dc:identifier>`. Other OPDS producers (some library
     * exporters, koreader's CalibreSync, etc.) do emit `<dc:identifier>`,
     * so this parser stays useful even if calibre-web users see nothing.
     */
    private fun parseDcIdentifiers(doc: Document?, feedUrl: String): Map<String, String> {
        if (doc == null) return emptyMap()
        val entries = doc.getElementsByTagNameNS("http://www.w3.org/2005/Atom", "entry")
        val result = mutableMapOf<String, String>()
        for (i in 0 until entries.length) {
            val entry = entries.item(i) as org.w3c.dom.Element
            val links = entry.getElementsByTagNameNS("http://www.w3.org/2005/Atom", "link")
            var epubHref: String? = null
            for (j in 0 until links.length) {
                val el = links.item(j) as org.w3c.dom.Element
                if (isAcquisitionRel(el.getAttribute("rel")) &&
                    isEpubMediaType(el.getAttribute("type"))
                ) {
                    epubHref = el.getAttribute("href").takeIf { it.isNotBlank() }
                    break
                }
            }
            if (epubHref == null) continue
            val dcId = firstNonBlankChildText(entry, DC_TERMS_NS, "identifier")
                ?: firstNonBlankChildText(entry, DC_ELEMENTS_NS, "identifier")
                ?: continue
            result[absolutize(feedUrl, epubHref)] = dcId
        }
        return result
    }

    private fun firstNonBlankChildText(
        entry: org.w3c.dom.Element,
        ns: String,
        name: String,
    ): String? {
        val list = entry.getElementsByTagNameNS(ns, name)
        for (i in 0 until list.length) {
            val text = (list.item(i) as org.w3c.dom.Element).textContent?.trim()
            if (!text.isNullOrEmpty()) return text
        }
        return null
    }

    /** See [OpdsFeed.latestHref]. */
    private fun parseLatestHref(doc: Document?, feedUrl: String): String? {
        if (doc == null) return null
        var byPath: String? = null
        val links = doc.getElementsByTagNameNS(ATOM_NAMESPACE, "link")
        for (i in 0 until links.length) {
            val el = links.item(i) as org.w3c.dom.Element
            val parent = el.parentNode?.localName
            if (parent != "feed" && parent != "entry") continue
            if (!el.getAttribute("type").startsWith("application/atom+xml")) continue
            val href = el.getAttribute("href").takeIf { it.isNotBlank() } ?: continue
            val absolute = absolutize(feedUrl, href)
            if (el.getAttribute("rel") == SORT_NEW_REL) return absolute
            if (byPath == null && parent == "entry" && isLatestByAddress(absolute)) byPath = absolute
        }
        return byPath
    }

    private fun isLatestByAddress(address: String): Boolean {
        val url = address.toHttpUrlOrNull() ?: return false
        return url.pathSegments.lastOrNull { it.isNotEmpty() } in LATEST_PATHS ||
            url.queryParameter("sort_order") == "release_date"
    }

    private fun parseSearchLink(doc: Document?, feedUrl: String): OpdsSearchLink? {
        if (doc == null) return null
        val links = doc.getElementsByTagNameNS("http://www.w3.org/2005/Atom", "link")
        for (i in 0 until links.length) {
            val el = links.item(i) as org.w3c.dom.Element
            // Only top-level feed links, not entry links.
            if (el.parentNode?.localName != "feed") continue
            if (el.getAttribute("rel") != "search") continue
            val href = el.getAttribute("href").takeIf { it.isNotBlank() } ?: continue
            val type = el.getAttribute("type")
            val isDescription = type.startsWith("application/opensearchdescription+xml")
            return if (isDescription) {
                val absolute = absolutize(feedUrl, href)
                OpdsSearchLink(href = absolute, baseUrl = absolute, isDescription = true)
            } else {
                OpdsSearchLink(href = href, baseUrl = feedUrl, isDescription = false)
            }
        }
        return null
    }

    private suspend fun fetchSearchTemplate(descriptionUrl: String): String = withContext(Dispatchers.IO) {
        val response = okHttp.newCall(Request.Builder().url(descriptionUrl).get().build()).execute()
        response.use {
            require(it.isSuccessful) {
                "OpenSearch description fetch ${it.code} for ${redactUrl(descriptionUrl)}"
            }
            val bytes = it.body!!.bytes()
            val doc = parseXmlOrNull(bytes)
                ?: error("OpenSearch description is not valid XML")
            val urls = doc.getElementsByTagNameNS("http://a9.com/-/spec/opensearch/1.1/", "Url")
            var atomTemplate: String? = null
            var fallbackTemplate: String? = null
            for (i in 0 until urls.length) {
                val el = urls.item(i) as org.w3c.dom.Element
                val template = el.getAttribute("template").takeIf { t -> t.isNotBlank() } ?: continue
                if (!template.contains("{searchTerms}")) continue
                val type = el.getAttribute("type")
                if (type.startsWith("application/atom+xml")) {
                    atomTemplate = template; break
                }
                if (fallbackTemplate == null) fallbackTemplate = template
            }
            atomTemplate ?: fallbackTemplate
                ?: error("OpenSearch description has no Url template with {searchTerms}")
        }
    }

    private fun applyTemplate(template: String, query: String): String {
        val encoded = URLEncoder.encode(query, "UTF-8")
        // OpenSearch optional parameters use a trailing "?" — clear them; substitute searchTerms.
        return OPTIONAL_PARAM.replace(template) { "" }
            .replace("{searchTerms}", encoded)
    }

    private fun absolutize(base: String, href: String): String {
        if (href.startsWith("http://") || href.startsWith("https://")) return href
        val baseUrl = base.toHttpUrl()
        val resolved = baseUrl.resolve(href) ?: return href
        return resolved.toString()
    }

    private companion object {
        private val OPTIONAL_PARAM = Regex("""\{[^{}]+\?\}""")
        private val HTML_TAG = Regex("""<[^>]+>""")
        private val WHITESPACE_RUN = Regex("""\s+""")
        private val CALIBRE_DOWNLOAD_REGEX = Regex("""/opds/download/(\d+)/[^/?]+/?(?:\?.*)?$""")
        private const val DC_TERMS_NS = "http://purl.org/dc/terms/"
        private const val DC_ELEMENTS_NS = "http://purl.org/dc/elements/1.1/"

        private const val SORT_NEW_REL = "http://opds-spec.org/sort/new"
        /**
         * Last path segments of a newest-books navigation entry, for servers with no sort/new
         * link: Calibre-Web's `/opds/new`, Kavita's `/recently-added`, and the calibre content
         * server's `/opds/navcatalog/4f6e6577657374` (hex of its internal "Onewest" key).
         * Project Gutenberg's Latest entry is matched by its `sort_order=release_date` query instead.
         */
        private val LATEST_PATHS = setOf("new", "recently-added", "4f6e6577657374")

        private const val THUMBNAIL_REL = "http://opds-spec.org/image/thumbnail"

        /** Non-standard short form, emitted by Flibusta among others. */
        private const val SHORT_THUMBNAIL_REL = "http://opds-spec.org/thumbnail"
        private const val IMAGE_REL = "http://opds-spec.org/image"

        /**
         * A `data:` cover is unusable here: OkHttp cannot resolve or request a
         * non-HTTP scheme, Coil has no `data:` fetcher, and Gutenberg inlines
         * several kilobytes of base64 per navigation entry. Drop them rather
         * than carrying them through the model to a guaranteed fallback tile.
         */
        fun isFetchableCoverHref(href: String): Boolean =
            !href.startsWith("data:", ignoreCase = true)
    }
}
