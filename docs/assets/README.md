# README screenshots

The two library frames were captured on 2026-11-13, after the rename to
Quinio, from a debug build of that day's checkout on a disposable emulator.
Their eight books are public-domain classics and essay collections in the
[Standard Ebooks](https://standardebooks.org) editions, which dedicate their
own work, covers included, to the public domain. They were imported through
Quinio's ordinary EPUB file picker. Both frames are losslessly encoded as WebP
with identical decoded pixels.

The two reader frames were captured on 2026-10-28 from the local Android
development checkout based on `5ed3839`, including its pending appearance
changes, and are unaltered PNG captures. Their book was copied read-only from
the owner's CWA library storage and imported the same way. This did not change
a production book, credential or account.

The three AI frames were captured on 2026-11-15 from the same kind of debug
build and emulator, with the same eight books, signed in to a throwaway account
on a Quinio Server running on the capture machine. Their text is real model
output, not a mock-up: the server called `claude-haiku-5-5` through Anthropic's
OpenAI-compatible endpoint, with Wikipedia and OpenLibrary as sources. Four of
the books were marked finished through the server's progress API and three were
opened in the reader, so the profile had a reading history to describe. They
are losslessly encoded as WebP with identical decoded pixels.

Android screenshot demo mode standardizes the clock and hides notification
icons in all seven. No EPUBs or private connection details are included in the
documentation assets.

- `readme-library-sage.webp`: the imported covers and a book in progress, Sage
  and Artwork.
- `readme-library-midnight.webp`: the same library, Midnight and Plain.
- `readme-reader.png`: an actual Sherlock Holmes page after reopening the book,
  using Sepia, Literata and full-screen reading.
- `readme-reader-preferences.png`: the reader's independent page/font controls.
- `readme-ai-opt-in.webp`: the AI settings, with provider and source status and
  the per-account opt-in switched on.
- `readme-ai-insight.webp`: the generated insight on the Pride and Prejudice
  detail page.
- `readme-ai-profile.webp`: the generated reader profile.

The capture verifies EPUB import, cover/metadata extraction, opening and turning
pages, saved reading position, app palettes/backgrounds and reader preferences.
These offline imports do not verify OPDS authentication, a catalog download or
reading-state synchronization. All selected frames were visually inspected.
These are historical appearance captures from the checkouts identified above,
not evidence for later reader features or a deployment. For the separate memory
bookmark and stopping-distance workflow, see [Pause and return](../reader-pause.md);
its large-text example uses original synthetic text. Highlight screenshots have
their own provenance in [reader-highlights](reader-highlights/README.md) and
[reader-highlight-navigation](reader-highlight-navigation/README.md).
