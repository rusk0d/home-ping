package com.david.homeenv.ui

import com.david.homeenv.TestTexts
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Before
import org.junit.Test

class FridgeLimitsTest {
    @Before fun setUp() = TestTexts.install()

    private fun json(s: String) = JSONObject(s)

    @Test fun parsesTheApiLimits() {
        val l = FridgeLimits.from(json("""{"cold":-1,"warm":7,"hot":8,"minutes":30,"long_minutes":120}"""))
        assertEquals(FridgeLimits(-1.0, 7.0, 8.0, 30, 120), l)
    }

    @Test fun rejectsMissingOrInsaneLimits() {
        assertNull(FridgeLimits.from(null))
        assertNull(FridgeLimits.from(json("""{"cold":0,"warm":7,"hot":8,"minutes":30}""")))
        assertNull(FridgeLimits.from(json("""{"cold":null,"warm":7,"hot":8,"minutes":30,"long_minutes":120}""")))
        // cold must be below warm, warm at most hot, long at least minutes
        assertNull(FridgeLimits.from(json("""{"cold":7,"warm":7,"hot":8,"minutes":30,"long_minutes":120}""")))
        assertNull(FridgeLimits.from(json("""{"cold":0,"warm":9,"hot":8,"minutes":30,"long_minutes":120}""")))
        assertNull(FridgeLimits.from(json("""{"cold":0,"warm":7,"hot":8,"minutes":30,"long_minutes":20}""")))
        assertNull(FridgeLimits.from(json("""{"cold":0,"warm":7,"hot":8,"minutes":0,"long_minutes":120}""")))
    }

    @Test fun statusTexts() {
        val l = FridgeLimits(-0.5, 7.0, 8.0, 30, 120)
        assertEquals("normal", l.status(""))
        assertEquals("below -0.5 °C for 30+ min", l.status("cold"))
        assertEquals("above 7 °C for 30+ min", l.status("warm_low"))
        assertEquals("above 8 °C for 30+ min", l.status("warm_critical"))
        assertEquals("above 7 °C for 2+ h", l.status("warm_critical_duration"))
        assertEquals("new_state", l.status("new_state"))
    }

    @Test fun gaugeWidensForLimitsNearTheEnds() {
        assertEquals(-2.0, FridgeLimits.DEFAULT.scale.min, 0.0)
        assertEquals(10.0, FridgeLimits.DEFAULT.scale.max, 0.0)
        val wide = FridgeLimits(-3.0, 7.0, 9.5, 30, 120).scale
        assertEquals(-4.0, wide.min, 0.0)
        assertEquals(11.5, wide.max, 0.0)
        assertEquals(listOf(-3.0, 7.0, 9.5), wide.stops)
    }
}
