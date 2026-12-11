package com.david.homeenv.ui

import com.david.homeenv.R
import com.david.homeenv.TestTexts
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Before
import org.junit.Test

/**
 * The level bands (#503). They are defined in contracts/api.md ("Level bands") and mirrored in
 * web/index.html and the backend's /api/air `band`: a change here must be made there too.
 */
class LevelsTest {
    @Before fun setUp() = TestTexts.install()

    @Test fun widgetShortForms() {
        assertEquals("Stuffy", Txt.get(Levels.co2(1500).short))
        assertEquals("Poor", Txt.get(Levels.co2(2500).short))
        assertEquals("Fresh", Txt.get(Levels.co2(500).short))
        assertEquals("Mould risk", Txt.get(Levels.MOULD_RISK.text))
    }

    @Test fun co2Bands() {
        assertEquals("Fresh", Txt.get(Levels.co2(799).text))
        assertEquals("OK", Txt.get(Levels.co2(800).text))
        assertEquals("OK", Txt.get(Levels.co2(1199).text))
        assertEquals(R.color.poor, Levels.co2(1200).color)
        assertEquals(R.color.poor, Levels.co2(1999).color)
        assertEquals(R.color.bad, Levels.co2(2000).color)
    }

    @Test fun co2BandFromServer() {
        assertEquals(Levels.co2(500), Levels.co2Band("good"))
        assertEquals(Levels.co2(1000), Levels.co2Band("fair"))
        assertEquals(Levels.co2(1500), Levels.co2Band("stuffy"))
        assertEquals(Levels.co2(2500), Levels.co2Band("bad"))
        assertNull(Levels.co2Band(null))
        assertNull(Levels.co2Band("unknown"))
    }

    @Test fun humidityBands() {
        assertEquals("Very dry", Txt.get(Levels.humidity(29.9).text))
        assertEquals("Dry", Txt.get(Levels.humidity(30.0).text))
        assertEquals("Comfortable", Txt.get(Levels.humidity(40.0).text))
        assertEquals("Comfortable", Txt.get(Levels.humidity(60.0).text))
        assertEquals("Humid", Txt.get(Levels.humidity(60.1).text))
        assertEquals("Humid", Txt.get(Levels.humidity(70.0).text))
        assertEquals("Very humid", Txt.get(Levels.humidity(70.1).text))
    }

    @Test fun temperatureBands() {
        assertEquals("Cold", Txt.get(Levels.temperature(17.9).text))
        assertEquals("Cool", Txt.get(Levels.temperature(18.0).text))
        assertEquals("Comfortable", Txt.get(Levels.temperature(20.0).text))
        assertEquals("Comfortable", Txt.get(Levels.temperature(24.0).text))
        assertEquals("Warm", Txt.get(Levels.temperature(24.1).text))
        assertEquals("Warm", Txt.get(Levels.temperature(27.0).text))
        assertEquals("Hot", Txt.get(Levels.temperature(27.1).text))
    }

    @Test fun fridgeChipFromNodeAlert() {
        assertEquals("OK", Txt.get(Levels.fridge("").text))
        assertEquals("Warming", Txt.get(Levels.fridge("warm_low").text))
        assertEquals("Too warm", Txt.get(Levels.fridge("warm_critical").text))
        assertEquals("Too warm", Txt.get(Levels.fridge("warm_critical_duration").text))
        assertEquals("Too cold", Txt.get(Levels.fridge("cold").text))
        assertEquals("Alert", Txt.get(Levels.fridge("something_new").text))
    }

    @Test fun pressureTrend() {
        assertEquals("Storm likely", Txt.get(Levels.pressureTrend(-3.0).text))
        assertEquals("Falling", Txt.get(Levels.pressureTrend(-1.0).text))
        assertEquals("Steady", Txt.get(Levels.pressureTrend(0.0).text))
        assertEquals("Rising", Txt.get(Levels.pressureTrend(1.0).text))
        assertEquals("Clearing fast", Txt.get(Levels.pressureTrend(3.0).text))
    }

    @Test fun occupancyColours() {
        assertEquals(R.color.faint, Levels.occupancy(0.0))
        assertEquals(R.color.muted, Levels.occupancy(0.1))
        assertEquals(R.color.ok, Levels.occupancy(20.0))
        assertEquals(R.color.good, Levels.occupancy(60.0))
    }

    @Test fun dewPoint() {
        // Magnus/Sonntag: 20 °C at 50 % is about 9.3 °C; at 100 % the dew point is the temperature
        assertEquals(9.26, Levels.dewPoint(20.0, 50.0)!!, 0.05)
        assertEquals(20.0, Levels.dewPoint(20.0, 100.0)!!, 1e-9)
        assertNull(Levels.dewPoint(20.0, 0.0))
    }

    @Test fun scaleFractionAndBands() {
        val s = Levels.CO2
        assertEquals(0.0, s.fraction(0.0), 0.0)        // clamped below
        assertEquals(1.0, s.fraction(9999.0), 0.0)     // clamped above
        assertEquals(0.5, s.fraction(1700.0), 1e-9)
        assertEquals(listOf(0f, 400f / 2600, 800f / 2600, 1600f / 2600), s.bandStarts)
    }

    @Test(expected = IllegalArgumentException::class)
    fun scaleNeedsOneMoreColourThanStops() {
        Scale(0.0, 1.0, listOf(0.5), listOf(R.color.good))
    }
}
