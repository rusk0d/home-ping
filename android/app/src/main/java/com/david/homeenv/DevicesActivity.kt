package com.david.homeenv

import android.os.Bundle
import android.util.TypedValue
import android.view.MotionEvent
import android.view.ViewGroup
import android.widget.LinearLayout
import android.widget.TextView
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import com.david.homeenv.databinding.ActivityDevicesBinding
import com.david.homeenv.ui.AccentCard
import com.david.homeenv.ui.Levels
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import java.util.Locale

/**
 * Devices (#322): one card per node with what it reports about itself: WiFi signal, uptime,
 * heap, the last reset reason and restarts. `/api/devices` (`health`, the values Grafana gets
 * from `/api/metrics`) and `/api/restarts`; below them the server's checks (`/api/server_status`,
 * moved from Home, #325) and above them what needs a look (DeviceIssues, the red dot on Home's
 * devices button). Opened from that button, a swipe right on Home (a swipe left goes back) and
 * node alerts in the notification history (#321).
 */
class DevicesActivity : AppCompatActivity() {

    private lateinit var b: ActivityDevicesBinding

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        b = ActivityDevicesBinding.inflate(layoutInflater)
        setContentView(b.root)
        SwipeNav.slideFromLeft(this)
        b.back.setOnClickListener { finish() }
        b.swipeRefresh.setOnRefreshListener { load() }
    }

    private val swipe by lazy { SwipeNav(this, onLeft = { finish() }) }

    override fun dispatchTouchEvent(ev: MotionEvent): Boolean {
        swipe.onTouch(ev)
        return super.dispatchTouchEvent(ev)
    }

    override fun finish() {
        super.finish()
        SwipeNav.slideBackLeft(this)
    }

    override fun onResume() {
        super.onResume()
        load()
    }

    private fun load() {
        lifecycleScope.launch {
            val (devices, restarts, server) = withContext(Dispatchers.IO) {
                Triple(Api.getArray("/api/devices"), Api.getObject("/api/restarts"), Api.getObject("/api/server_status"))
            }
            b.swipeRefresh.isRefreshing = false
            render(devices, restarts, server)
        }
    }

    /** The last loaded data, to redraw after an issue is ignored or shown again (#380). */
    private var last: Triple<JSONArray?, JSONObject?, JSONObject?>? = null

    private fun rerender() {
        last?.let { (devices, restarts, server) -> render(devices, restarts, server) }
    }

    private fun render(devices: JSONArray?, restarts: JSONObject?, server: JSONObject?) {
        last = Triple(devices, restarts, server)
        b.cards.removeAllViews()
        if (devices == null) {
            b.status.setText(R.string.can_t_reach_the_server)
            return
        }
        b.status.setText(if (devices.length() == 0) R.string.devices_none_yet else R.string.devices_status)
        val issues = DeviceIssues.list(devices, restarts, server)
        val shown = DeviceIssues.visible(this, issues, complete = restarts != null && server != null)
        val ignored = issues.size - shown.size
        // An ignored issue's rows on its device card are muted too, not red (#428)
        val ignoredKeys = issues.filter { it !in shown }.map { it.key }.toSet()
        if (shown.isNotEmpty()) b.cards.addView(issuesCard(shown, ignored))
        else if (ignored > 0) b.cards.addView(newCard().apply { addView(ignoredLine(ignored)) })
        for (i in 0 until devices.length()) {
            val d = devices.optJSONObject(i) ?: continue
            b.cards.addView(card(d, restarts?.optJSONObject(d.optString("device")), ignoredKeys))
        }
        server?.let {
            b.cards.addView(heading(getString(R.string.devices_server)))
            b.cards.addView(newCard().also { card -> ServerStatus.fill(card, it) })
        }
    }

    /**
     * What needs a look, in red: the same list as the dot on Home's devices button. A tap on one
     * ignores it until it changes (#380); [ignored] of them are hidden already.
     */
    private fun issuesCard(issues: List<DeviceIssues.Issue>, ignored: Int): AccentCard = newCard().apply {
        accentColor = Levels.color(context, R.color.bad)
        addView(TextView(context).apply {
            text = if (issues.size == 1) getString(R.string.issues_one) else getString(R.string.issues_many, issues.size)
            setTextColor(Levels.color(context, R.color.bad))
            textSize = 15f
            setTypeface(typeface, android.graphics.Typeface.BOLD)
        })
        val ripple = TypedValue().also { theme.resolveAttribute(android.R.attr.selectableItemBackground, it, true) }.resourceId
        issues.forEach { issue ->
            addView(row("", issue.text, R.color.bad).apply {
                foreground = ContextCompat.getDrawable(context, ripple)
                setOnClickListener { confirmIgnore(issue) }
            })
        }
        addView(foot(getString(R.string.issues_tap_to_ignore)))
        if (ignored > 0) addView(ignoredLine(ignored))
    }

    private fun confirmIgnore(issue: DeviceIssues.Issue) {
        AlertDialog.Builder(this)
            .setTitle(R.string.ignore_title)
            .setMessage(getString(R.string.ignore_message, issue.text))
            .setPositiveButton(R.string.ignore) { _, _ ->
                DeviceIssues.ignore(this, issue)
                rerender()
            }
            .setNegativeButton(R.string.cancel, null)
            .show()
    }

    /** "2 ignored · show": brings the ignored issues back. */
    private fun ignoredLine(count: Int): TextView = foot(getString(R.string.ignored_show, count)).apply {
        setTextColor(Levels.color(context, R.color.text))
        setOnClickListener {
            DeviceIssues.unignoreAll(this@DevicesActivity)
            rerender()
        }
    }

    private fun foot(text: String): TextView {
        val dens = resources.displayMetrics.density
        return TextView(this).apply {
            this.text = text
            setTextColor(Levels.color(context, R.color.muted))
            textSize = 12f
            setPadding(0, (10 * dens).toInt(), 0, 0)
        }
    }

    private fun heading(text: String): TextView {
        val dens = resources.displayMetrics.density
        return TextView(this).apply {
            this.text = text
            setTextColor(Levels.color(context, R.color.muted))
            textSize = 13f
            setTypeface(typeface, android.graphics.Typeface.BOLD)
            isAllCaps = true
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
                .apply { topMargin = (12 * dens).toInt(); bottomMargin = (8 * dens).toInt() }
        }
    }

    /** An empty card with the screen's padding and spacing. */
    private fun newCard(): AccentCard {
        val dens = resources.displayMetrics.density
        return AccentCard(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding((16 * dens).toInt(), (14 * dens).toInt(), (16 * dens).toInt(), (12 * dens).toInt())
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
                .apply { bottomMargin = (12 * dens).toInt() }
        }
    }

    /** One node's card; what's red on it is muted instead while its issue is in [ignored] (#428). */
    private fun card(d: JSONObject, restarts: JSONObject?, ignored: Set<String>): AccentCard {
        val id = d.optString("device")
        /** Red for a value worth a look, muted while its issue ([DeviceIssues] key) is ignored. */
        fun bad(issue: String) = if ("$issue:$id" in ignored) R.color.muted else R.color.bad
        val offlineIgnored = "offline:$id" in ignored
        val name = d.optString("name").ifEmpty { id }
        val online = d.optBoolean("online")
        val known = d.optBoolean("known", true)   // in the backend's registry (#359)
        val h = d.optJSONObject("health") ?: JSONObject()

        val lastSeen = d.optTs("last_seen")
        val meta = listOfNotNull(
            getString(if (online) R.string.node_online else R.string.node_offline),
            lastSeen?.takeIf { !online }?.let { getString(R.string.node_last_seen, HomeFormat.whenText(it)) },
            id.takeIf { it != name },
            getString(R.string.node_not_in_list).takeIf { !known },
        ).joinToString(" · ")

        return newCard().apply {
            // A node not in the registry (e.g. retired) being offline is no issue: grey, not red;
            // nor is one whose "offline" was ignored (#428)
            val flagged = online || (known && !offlineIgnored)
            accentColor = Levels.color(context, when {
                online -> R.color.good
                flagged -> R.color.bad
                else -> R.color.faint
            })
            addView(HomeFormat.statusLine(context, name, meta, if (flagged) online else null))

            val rows = mutableListOf<Triple<String, String, Int?>>()
            h.optNum("rssi")?.toInt()?.let { rssi ->
                val (quality, color) = signal(rssi).let { (q, c) -> q to if (c == R.color.bad) bad("wifi") else c }
                rows += Triple(getString(R.string.row_wifi), getString(R.string.row_wifi_value, rssi, getString(quality)), color)
            }
            h.optNum("uptime")?.toInt()?.let { rows += Triple(getString(R.string.row_uptime), HomeFormat.uptime(it), null) }
            h.optNum("heap_free")?.let { free ->
                val parts = listOfNotNull(
                    getString(R.string.heap_free, kb(free)),
                    h.optNum("heap_min")?.let { getString(R.string.heap_lowest, kb(it)) },
                    h.optNum("heap_block")?.let { getString(R.string.heap_largest_block, kb(it)) },
                )
                rows += Triple(getString(R.string.row_heap), parts.joinToString(" · "), null)
            }
            if (h.has("radar_connected")) {
                val ok = h.optBoolean("radar_connected")
                rows += Triple(getString(R.string.row_radar), getString(if (ok) R.string.radar_ok else R.string.radar_not_responding),
                    if (ok) null else R.color.bad)
            }
            h.optString("reset_reason").takeIf { it.isNotEmpty() }?.let { reason ->
                rows += Triple(getString(R.string.row_last_reset), reason, if (HomeFormat.BAD_RESET_REASONS.any { reason.contains(it) }) bad("restarts") else null)
            }
            restarts?.let { r ->
                val day = r.optInt("last_24h")
                val week = r.optInt("last_7d")
                val counts = getString(R.string.restarts_counts, day, week)
                val value = r.optTs("last_restart")?.let { getString(R.string.restarts_counts_last, counts, HomeFormat.whenText(it)) } ?: counts
                rows += Triple(getString(R.string.row_restarts), value, if (day > DeviceIssues.MAX_RESTARTS_24H) bad("restarts") else null)
            }
            if (rows.isEmpty()) rows += Triple("", getString(R.string.node_no_health), null)
            rows.forEach { (label, value, color) -> addView(row(label, value, color)) }
        }
    }

    /** "Label   value" (just the value when [label] is empty), the value in [color] when it's worth a look. */
    private fun row(label: String, value: String, color: Int?): LinearLayout {
        val dens = resources.displayMetrics.density
        return LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
                .apply { topMargin = (8 * dens).toInt() }
            if (label.isNotEmpty()) addView(TextView(context).apply {
                text = label
                setTextColor(Levels.color(context, R.color.muted))
                textSize = 13f
                layoutParams = LinearLayout.LayoutParams((92 * dens).toInt(), ViewGroup.LayoutParams.WRAP_CONTENT)
            })
            addView(TextView(context).apply {
                text = value
                setTextColor(Levels.color(context, color ?: R.color.text))
                textSize = 13f
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
            })
        }
    }

    private fun kb(bytes: Double) = getString(R.string.kb, "%.0f".format(Locale.US, bytes / 1024))

    /** The usual WiFi bands: from about -70 dBm on, drops and slow reconnects get likely. */
    private fun signal(rssi: Int): Pair<Int, Int?> = when {
        rssi >= -60 -> R.string.signal_good to null
        rssi >= -70 -> R.string.signal_fair to null
        rssi >= -80 -> R.string.signal_weak to R.color.ok
        else -> R.string.signal_poor to R.color.bad
    }
}
