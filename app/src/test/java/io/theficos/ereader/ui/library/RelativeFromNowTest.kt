package io.theficos.ereader.ui.library

import com.google.common.truth.Truth.assertThat
import java.time.Instant
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [33], application = android.app.Application::class)
class RelativeFromNowTest {
    private val now = Instant.parse("2026-11-15T20:00:00Z")

    @Test fun `a past moment reads as time ago`() {
        assertThat(relativeFromNow(now.minusSeconds(180), now)).isEqualTo("3 minutes ago")
    }

    @Test fun `a server stamp slightly ahead of this device's clock still reads as just now`() {
        assertThat(relativeFromNow(now.plusSeconds(2), now)).isEqualTo(relativeFromNow(now, now))
    }
}
