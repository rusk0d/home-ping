package com.david.homeenv

import android.content.Context
import android.view.View
import android.widget.TextView
import androidx.appcompat.app.AlertDialog
import com.david.homeenv.HomeFormat.valueWithUnit
import com.david.homeenv.databinding.FragmentHomeBinding
import com.david.homeenv.ui.FridgeLimits
import com.david.homeenv.ui.Level
import com.david.homeenv.ui.Levels
import com.david.homeenv.ui.SparklineView
import com.david.homeenv.ui.Txt
import org.json.JSONArray
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Date
import java.util.Locale

// The Home screen's cards, one renderer each (#306, R5), fed from /api/dashboard
// (contracts/api.md). HomeFragment only loads the data and calls them.

/**
 * A node from /api/devices: [name] and [role] ("room" / "fridge") from the backend's registry
 * (#306); [known]: in that registry, false for e.g. a retired node (#359; true from an older backend).
 */
class Device(val id: String, val name: String, val role: String, val online: Boolean, val known: Boolean) {
    companion object {
        fun list(devices: JSONArray?): List<Device> = (0 until (devices?.length() ?: 0)).mapNotNull { i ->
            val d = devices?.optJSONObject(i) ?: return@mapNotNull null
            val id = d.optString("device")
            Device(id, d.optString("name").ifEmpty { id }, d.optString("role").ifEmpty { "room" }, d.optBoolean("online"),
                d.optBoolean("known", true))
        }
    }
}

/** A card: [render] its data, [updateAge] every few seconds (only cards with a reading time). */
abstract class HomeCard(protected val b: FragmentHomeBinding) {
    protected val ctx: Context get() = b.root.context

    open fun updateAge(now: Long) {}

    /** Seconds since [ts], or null. */
    protected fun ageS(ts: Date?, now: Long): Long? = ts?.let { (now - it.time) / 1000 }
}

/** The device entry of /api/latest_all with the newest [tsKey] (env_ts / co2_ts), or null. */
private fun JSONObject.newestBy(tsKey: String, filter: (JSONObject) -> Boolean = { true }): JSONObject? =
    keys().asSequence().mapNotNull { optJSONObject(it) }
        .filter { it.has(tsKey) && !it.isNull(tsKey) && filter(it) }
        .maxByOrNull { it.optString(tsKey) }   // ISO 8601 UTC strings sort by time

/** Temperature and humidity: the room device with the newest env reading. */
class RoomCard(b: FragmentHomeBinding) : HomeCard(b) {
    private var envTs: Date? = null

    fun render(latest: JSONObject, air: JSONObject?) {
        // The BME280 moved boards in the node merge (#57); not the fridge (#290): the backend
        // marks which entries are the room's (`room`, #306)
        val main = latest.newestBy("env_ts") { it.optBoolean("room", true) }
        val temp = main?.optNum("temp")
        val hum = main?.optNum("humidity")
        b.tempValue.text = valueWithUnit(ctx, temp?.let { "%.1f".format(Locale.US, it) }, "°C")
        b.humidityValue.text = valueWithUnit(ctx, hum?.let { "%.0f".format(Locale.US, it) }, "%")
        Levels.applyChip(b.tempChip, temp?.let(Levels::temperature))
        // Humid for hours (/api/air mould_risk, #177): the chip says so instead of the level
        val mould = air?.optBoolean("mould_risk") == true
        Levels.applyChip(b.humidityChip, if (mould && hum != null) Levels.MOULD_RISK else hum?.let(Levels::humidity))
        val dew = if (temp != null && hum != null) Levels.dewPoint(temp, hum) else null
        b.humidityDew.text = dew?.let { Txt.get(R.string.room_dew, "%.0f".format(Locale.US, it)) } ?: ""
        // env_ts is the env reading's own time; `ts` can be the radar's (contracts/api.md, #11)
        envTs = main?.optTs("env_ts")
    }

    override fun updateAge(now: Long) {
        val age = ageS(envTs, now)
        b.tempAge.text = HomeFormat.age(age)
        b.humidityAge.text = HomeFormat.age(age)
        val stale = age != null && age > STALE_S
        b.cardTemp.stale = stale
        b.cardHum.stale = stale
    }

    private companion object {
        // Seconds without a new reading before the card is dimmed (~3 missed publishes, as on the web)
        const val STALE_S = 90
    }
}

/** CO₂: the device with the newest CO₂ reading (the main node since the merge, #57). */
class Co2Card(b: FragmentHomeBinding) : HomeCard(b) {
    private var co2Ts: Date? = null

    fun render(latest: JSONObject, air: JSONObject?) {
        val node = latest.newestBy("co2_ts")
        // `co2` is null whenever the reading isn't valid
        val ppm = node?.optNum("co2")?.toInt()
        val sensorOk = node?.takeIf { it.has("co2_ok") && !it.isNull("co2_ok") }?.optBoolean("co2_ok")
        b.co2Value.text = ppm?.toString() ?: "--"
        b.co2Gauge.value = ppm?.toDouble()
        if (ppm != null) {
            // The server's band (/api/air), when it is about this same reading (#127)
            val serverBand = air?.takeIf { it.optNum("co2")?.toInt() == ppm }?.optString("band")
            val level = Levels.co2Band(serverBand) ?: Levels.co2(ppm)
            Levels.applyChip(b.co2Chip, level)
            b.cardCo2.accentColor = Levels.color(ctx, level.color)
        } else {
            Levels.applyChip(b.co2Chip, if (node != null) Level(R.string.level_no_valid_reading, R.color.ok) else null)
            b.cardCo2.accentColor = Levels.color(ctx, R.color.faint)
        }
        b.co2SensorStatus.text = when (sensorOk) {
            true -> Txt.get(R.string.co2_sensor_ok)
            false -> Txt.get(R.string.co2_sensor_fault)
            null -> Txt.get(R.string.placeholder_sensor)
        }
        co2Ts = node?.optTs("co2_ts")
        // How often and how long the windows were open today (#426): the backend's window spells
        val aired = air?.optJSONObject("aired_today")
        b.co2Aired.visibility = if (aired != null) View.VISIBLE else View.GONE
        if (aired != null) b.co2Aired.text = airedText(aired.optInt("count"), aired.optInt("minutes"))
    }

    /** "aired 3× today · 41 min", "aired once today · 18 min", "not aired yet today". */
    private fun airedText(count: Int, minutes: Int): String = when (count) {
        0 -> Txt.get(R.string.aired_none)
        1 -> Txt.get(R.string.aired_once, HomeFormat.minutesText(minutes))
        else -> Txt.get(R.string.aired_many, count, HomeFormat.minutesText(minutes))
    }

    override fun updateAge(now: Long) {
        val age = ageS(co2Ts, now)
        b.co2Age.text = HomeFormat.age(age)
        b.cardCo2.stale = age != null && age > STALE_S
    }

    private companion object {
        const val STALE_S = 180
    }
}

/** Occupied now: the combined radar state. */
class OccupancyNowCard(b: FragmentHomeBinding) : HomeCard(b) {
    fun render(latest: JSONObject) {
        val combined = latest.optJSONObject("combined") ?: return
        // Both null when no radar reported recently
        val occupied = combined.optNum("occupied")?.let { it == 1.0 }
        b.occupiedValue.text = Txt.get(when (occupied) { true -> R.string.yes; false -> R.string.no; null -> R.string.placeholder_dash })
        Levels.applyChip(b.occupiedChip, when (occupied) {
            true -> Level(R.string.level_occupied, R.color.good)
            false -> Level(R.string.level_vacant, R.color.muted)
            null -> null
        })
        b.cardOccNow.accentColor = Levels.color(ctx, if (occupied == true) R.color.good else R.color.faint)
        b.confidenceValue.text = Txt.get(R.string.confidence_value,
            combined.optNum("confidence")?.let { "%.0f%%".format(Locale.US, it) } ?: Txt.get(R.string.placeholder_dash))
    }
}

/** The fridge (#290): the node with role "fridge" in /api/devices (#306). */
class FridgeCard(b: FragmentHomeBinding) : HomeCard(b) {
    private var fridgeTs: Date? = null

    private var limits = FridgeLimits.current

    /** Set by Home: start a "Loading the fridge" hold of n minutes, or end it (0) (#419). */
    var onLoading: ((Int) -> Unit)? = null
    private var loadingUntil: Date? = null

    init {
        b.fridgeGauge.scale = limits.scale
        b.fridgeLoading.setOnClickListener { askLoading() }
    }

    fun render(latest: JSONObject, devices: List<Device>) {
        val fridge = devices.firstOrNull { it.role == "fridge" }?.let { latest.optJSONObject(it.id) }
        // The node's own alert limits (#417): the gauge and the status text follow them
        val newLimits = FridgeLimits.from(fridge?.optJSONObject("limits")) ?: FridgeLimits.DEFAULT
        if (newLimits != limits) {
            limits = newLimits
            b.fridgeGauge.scale = newLimits.scale
        }
        FridgeLimits.current = newLimits
        loadingUntil = fridge?.optTs("loading_until")
        showLoading(System.currentTimeMillis())
        val temp = fridge?.optNum("temp")
        // optString() turns a JSON null into "null"
        val alert = fridge?.takeUnless { it.isNull("alert") }?.optString("alert").orEmpty()
        b.fridgeValue.text = valueWithUnit(ctx, temp?.let { "%.1f".format(Locale.US, it) }, "°C")
        Levels.applyChip(b.fridgeAlert, temp?.let { Levels.fridge(alert) })
        b.fridgeGauge.value = temp
        // The door left open (#361, the backend's door push #336): it leads the status, in red
        val doorOpen = fridge?.optBoolean("door_open") == true
        val door = if (!doorOpen) null else fridge?.optTs("door_open_since")
            ?.let { Txt.get(R.string.fridge_door_open_since, SimpleDateFormat("HH:mm", Locale.getDefault()).format(it)) }
            ?: Txt.get(R.string.fridge_door_open)
        b.fridgeStatus.text = when {
            fridge == null || temp == null -> Txt.get(R.string.fridge_no_data)
            door != null && alert.isEmpty() -> door   // "normal" isn't worth saying next to the door
            door != null -> "$door · ${limits.status(alert)}"
            else -> limits.status(alert)
        }
        b.fridgeStatus.setTextColor(Levels.color(ctx, if (door != null) R.color.bad else R.color.muted))
        // The temperature's own time (#402): `ts` is the newest message, which during a sensor
        // error (#395) has no temperature, so the last one would look fresh
        fridgeTs = fridge?.optTs("env_ts") ?: fridge?.optTs("ts")
    }

    /**
     * Today's lowest and highest (#332): the extremes of /api/hourly's `min_fridge` /
     * `max_fridge` (#331), so a short spike shows even when the hour's average hides it.
     */
    fun renderToday(hourly: JSONArray) {
        val items = (0 until hourly.length()).mapNotNull { hourly.optJSONObject(it) }
        val lo = items.mapNotNull { it.optNum("min_fridge") }.minOrNull()
        val hi = items.mapNotNull { it.optNum("max_fridge") }.maxOrNull()
        b.fridgeRange.visibility = if (lo != null && hi != null) View.VISIBLE else View.GONE
        if (lo != null && hi != null) b.fridgeRange.text = Txt.get(R.string.fridge_today_range,
            "%.1f".format(Locale.US, lo), "%.1f".format(Locale.US, hi))
    }

    /** The hold while it's on, else null: it runs out on its own, between two loads too. */
    private fun activeHold(now: Long) = loadingUntil?.takeIf { it.time > now }

    private fun showLoading(now: Long) {
        b.fridgeLoading.text = activeHold(now)
            ?.let { Txt.get(R.string.fridge_paused_until, SimpleDateFormat("HH:mm", Locale.getDefault()).format(it)) }
            ?: Txt.get(R.string.loading_it_pause_alerts)
    }

    /**
     * Loading the fridge (#419): with the door open the probe's air warms fast, so the door push
     * and "too warm" are near certain. Pausing holds them; anything still on afterwards is pushed.
     */
    private fun askLoading() {
        val until = activeHold(System.currentTimeMillis())
        val dialog = AlertDialog.Builder(ctx).setTitle(R.string.fridge_loading_title)
        if (until != null) {
            dialog.setMessage(ctx.getString(R.string.fridge_loading_paused, SimpleDateFormat("HH:mm", Locale.getDefault()).format(until)))
                .setPositiveButton(R.string.fridge_resume_now) { _, _ -> onLoading?.invoke(0) }
                .setNegativeButton(R.string.fridge_keep_paused, null)
        } else {
            val items = arrayOf(ctx.getString(R.string.fridge_pause_1h), ctx.getString(R.string.fridge_pause_2h))
            dialog.setItems(items) { _, which ->
                onLoading?.invoke(if (which == 0) 60 else 120)
            }.setNegativeButton(R.string.cancel, null)
        }
        dialog.show()
    }

    override fun updateAge(now: Long) {
        showLoading(now)
        val age = ageS(fridgeTs, now)
        b.fridgeAge.text = HomeFormat.age(age)
        b.cardFridge.stale = age != null && age > STALE_S
    }

    private companion object {
        const val STALE_S = 120
    }
}

/** Pressure and its 3 h trend (/api/air). */
class PressureCard(b: FragmentHomeBinding) : HomeCard(b) {
    fun render(air: JSONObject) {
        val pressure = air.optNum("pressure")
        b.pressureValue.text = valueWithUnit(ctx, pressure?.let { "%.0f".format(Locale.US, it) }, "hPa")
        val delta = air.optNum("pressure_3h_change")
        Levels.applyChip(b.pressureChip, delta?.let(Levels::pressureTrend))
        b.pressureTrend.text = delta?.let { Txt.get(R.string.pressure_trend, "%+.1f".format(Locale.US, it)) }
            ?: Txt.get(R.string.pressure_trend_none)
    }
}

/** Today's hours (/api/hourly): the temperature and humidity sparklines and the occupancy bars. */
class HourlyCard(b: FragmentHomeBinding) : HomeCard(b) {
    fun render(hourly: JSONArray) {
        // Buckets since the server's local midnight, newest first; a missing hour = no
        // data. "Today" and the current hour come from the newest bucket (as on the web)
        // so the chart is right even if the phone is in another timezone than the server.
        val newest = hourly.optJSONObject(0)?.optString("hour").orEmpty()
        val today = if (newest.length >= 13) newest.substring(0, 10)
            else SimpleDateFormat("yyyy-MM-dd", Locale.US).format(Date())
        val current = newest.takeIf { it.length >= 13 }?.substring(11, 13)?.toIntOrNull()
            ?: Calendar.getInstance().get(Calendar.HOUR_OF_DAY)
        val byHour = mutableMapOf<Int, Double>()
        val temps = sortedMapOf<Int, Double>()
        val hums = sortedMapOf<Int, Double>()
        for (i in 0 until hourly.length()) {
            val item = hourly.optJSONObject(i) ?: continue
            val hour = item.optString("hour")              // "YYYY-MM-DD HH:00"
            if (!hour.startsWith(today) || hour.length < 13) continue
            val h = hour.substring(11, 13).toIntOrNull() ?: continue
            item.optNum("avg_temp")?.let { temps[h] = it }
            item.optNum("avg_humidity")?.let { hums[h] = it }
            byHour[h] = item.optNum("avg_occupancy") ?: continue
        }
        // Sparklines: hourly averages since midnight (/api/hourly; no finer data in the API yet)
        spark(b.tempSpark, b.tempRange, temps.values.toList(), "%.1f", "°")
        spark(b.humiditySpark, b.humidityRange, hums.values.toList(), "%.0f", "%")
        b.occupancyBars.setData(byHour, current)

        val total = byHour.values.sum() / 100.0
        val peak = byHour.filterValues { it > 0 }.maxByOrNull { it.value }
        val hours = "%.1f".format(Locale.US, total)
        b.occSummary.text = if (peak == null) Txt.get(R.string.occ_today, hours)
            else Txt.get(R.string.occ_today_busiest, hours, "%02d:00".format(peak.key))
    }

    private fun spark(spark: SparklineView, range: TextView, values: List<Double>, fmt: String, unit: String) {
        spark.setPoints(values)
        range.text = if (values.size < 2) "" else
            Txt.get(R.string.today_range, fmt.format(Locale.US, values.min()), fmt.format(Locale.US, values.max()), unit)
    }
}

/** The last 24 h averages (/api/stats24h_combined). */
class StatsCard(b: FragmentHomeBinding) : HomeCard(b) {
    fun render(stats: JSONObject) {
        b.statsAvgTemp.text = valueWithUnit(ctx, stats.optNum("avg_temp")?.let { "%.1f".format(Locale.US, it) }, "°C")
        b.statsAvgHumidity.text = valueWithUnit(ctx, stats.optNum("avg_humidity")?.let { "%.0f".format(Locale.US, it) }, "%")
        b.statsAvgOccupancy.text = valueWithUnit(ctx, stats.optNum("avg_occupancy")?.let { "%.0f".format(Locale.US, it) }, "%")
        b.statsOccupiedHours.text = stats.optNum("occupied_hours")?.let { HomeFormat.hours(it) } ?: Txt.get(R.string.placeholder_dash)
    }
}
