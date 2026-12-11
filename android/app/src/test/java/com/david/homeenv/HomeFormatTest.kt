package com.david.homeenv

import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Before
import org.junit.Test
import java.time.LocalDateTime
import java.time.ZoneId
import java.util.Date
import java.util.Locale
import java.util.TimeZone

class HomeFormatTest {
    private lateinit var zone: TimeZone
    private lateinit var locale: Locale

    @Before fun fixZone() {
        TestTexts.install()
        zone = TimeZone.getDefault(); locale = Locale.getDefault()
        TimeZone.setDefault(TimeZone.getTimeZone("Europe/Budapest")); Locale.setDefault(Locale.US)
    }

    @After fun restoreZone() {
        TimeZone.setDefault(zone); Locale.setDefault(locale)
    }

    private fun at(s: String) = Date.from(LocalDateTime.parse(s).atZone(ZoneId.of("Europe/Budapest")).toInstant())

    @Test fun age() {
        assertEquals("waiting…", HomeFormat.age(null))
        assertEquals("just now", HomeFormat.age(4))
        assertEquals("59s ago", HomeFormat.age(59))
        assertEquals("1m ago", HomeFormat.age(60))
        assertEquals("1h ago", HomeFormat.age(3600))
    }

    @Test fun whenText() {
        val now = at("2026-01-01T09:00")
        assertEquals("today 03:30", HomeFormat.whenText(at("2026-01-01T03:30"), now))
        // across the year end (#385)
        assertEquals("yesterday 23:10", HomeFormat.whenText(at("2025-12-31T23:10"), now))
        assertEquals("Dec 30 23:10", HomeFormat.whenText(at("2025-12-30T23:10"), now))
    }

    @Test fun durations() {
        assertEquals("5m", HomeFormat.uptime(300))
        assertEquals("2h 5m", HomeFormat.uptime(7500))
        assertEquals("1d 1h", HomeFormat.uptime(90000))
        assertEquals("41 min", HomeFormat.minutesText(41))
        assertEquals("1 h", HomeFormat.minutesText(60))
        assertEquals("2 h 15 min", HomeFormat.minutesText(135))
        assertEquals("1h 30m", HomeFormat.hours(1.5))
    }
}
