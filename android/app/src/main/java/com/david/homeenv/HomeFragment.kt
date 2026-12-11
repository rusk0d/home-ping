package com.david.homeenv

import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.util.TypedValue
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.style.ForegroundColorSpan
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.Toast
import androidx.core.content.ContextCompat
import androidx.fragment.app.Fragment
import androidx.lifecycle.lifecycleScope
import com.david.homeenv.HistoryActivity.Metric
import com.david.homeenv.databinding.FragmentHomeBinding
import com.david.homeenv.ui.Levels
import org.json.JSONArray
import org.json.JSONObject
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

// Home screen, styled after the web dashboard (#30). Endpoints: contracts/api.md
class HomeFragment : Fragment() {

    companion object {
        private const val TAG = "HomeFragment"
        private const val REFRESH_MS = 60_000L
        private const val AGE_TICK_MS = 10_000L
    }

    private val handler = Handler(Looper.getMainLooper())

    /** The card renderers (HomeCards.kt, #306); they hold the binding, so they live with the view. */
    private class Cards(b: FragmentHomeBinding) {
        val room = RoomCard(b)
        val co2 = Co2Card(b)
        val occupancyNow = OccupancyNowCard(b)
        val fridge = FridgeCard(b)
        val pressure = PressureCard(b)
        val hourly = HourlyCard(b)
        val stats = StatsCard(b)
        /** The ones with a reading time ("x ago", stale dimming) */
        val aged = listOf(room, co2, fridge)
    }
    private var cards: Cards? = null

    // Offline banner: set when /api/latest_all can't be fetched; lastOkAt = last successful load
    private var serverDown = false
    private var lastOkAt: Long? = null

    private val refreshLoop = object : Runnable {
        override fun run() {
            loadDashboardData()
            handler.postDelayed(this, REFRESH_MS)
        }
    }
    private val ageLoop = object : Runnable {
        override fun run() {
            updateAges()
            handler.postDelayed(this, AGE_TICK_MS)
        }
    }

    // View binding; only valid between onCreateView and onDestroyView
    private var _b: FragmentHomeBinding? = null
    private val b get() = _b!!

    override fun onCreateView(inflater: LayoutInflater, container: ViewGroup?, savedInstanceState: Bundle?): View {
        _b = FragmentHomeBinding.inflate(inflater, container, false)
        cards = Cards(b).also { c ->
            // "Loading the fridge" (#419): the backend holds the fridge pushes, then Home reloads
            c.fridge.onLoading = { minutes ->
                viewLifecycleOwner.lifecycleScope.launch {
                    val done = withContext(Dispatchers.IO) {
                        Api.postForObject("/api/fridge/loading", JSONObject().put("minutes", minutes))
                    }
                    if (done == null) Toast.makeText(requireContext(), R.string.couldnt_reach_the_server, Toast.LENGTH_SHORT).show()
                    loadDashboardData()
                }
            }
        }
        return b.root
    }

    override fun onDestroyView() {
        super.onDestroyView()
        cards = null
        _b = null
    }

    override fun onViewCreated(view: View, savedInstanceState: Bundle?) {
        super.onViewCreated(view, savedInstanceState)
        b.occLegend.text = buildLegend()
        val bad = Levels.color(requireContext(), R.color.bad)
        b.offlineBanner.setTextColor(bad)
        b.offlineBanner.background = GradientDrawable().apply {
            cornerRadius = 12 * resources.displayMetrics.density
            setColor(Levels.withAlpha(bad, 0.14f))
        }
        b.swipeRefresh.setOnRefreshListener { loadDashboardData() }
        historyTaps()
    }

    /**
     * A tap on a card opens its chart in History (#329; it replaced the History button; the
     * fridge since #332).
     */
    private fun historyTaps() {
        val taps = listOf<Pair<View, Metric>>(
            b.cardTemp to Metric.TEMPERATURE, b.cardHum to Metric.HUMIDITY,
            b.cardPres to Metric.PRESSURE, b.cardOccNow to Metric.OCCUPANCY,
            b.cardCo2 to Metric.CO2, b.cardFridge to Metric.FRIDGE, b.cardOcc to Metric.OCCUPANCY,
            // Last 24 hours: the small cards around these values
            b.statsAvgTemp.parent as View to Metric.TEMPERATURE,
            b.statsAvgHumidity.parent as View to Metric.HUMIDITY,
            b.statsAvgOccupancy.parent as View to Metric.OCCUPANCY,
            b.statsOccupiedHours.parent as View to Metric.OCCUPANCY,
        )
        // The ripple; the cards clip it to their rounded corners
        val ripple = TypedValue().also { requireContext().theme.resolveAttribute(android.R.attr.selectableItemBackground, it, true) }.resourceId
        for ((card, metric) in taps) {
            card.foreground = ContextCompat.getDrawable(requireContext(), ripple)
            card.setOnClickListener { startActivity(HistoryActivity.open(requireContext(), metric)) }
        }
    }

    override fun onResume() {
        super.onResume()
        // Re-add the location auto-arm geofence each time (it replaces itself; the controls are
        // in the notification settings since #236): Play services can drop it, e.g. after its
        // data is cleared or location was off, and nothing else would notice (#239)
        HomeGeofence.register(requireContext())
        handler.post(refreshLoop)
        handler.postDelayed(ageLoop, AGE_TICK_MS)
    }

    override fun onPause() {
        super.onPause()
        handler.removeCallbacks(refreshLoop)
        handler.removeCallbacks(ageLoop)
    }

    // ---------- networking (Api: blocking, null on failure) ----------
    // Coroutines in the view's lifecycle scope: the blocking calls run on Dispatchers.IO,
    // and the results are dropped if the view is gone by then (#125).

    private class Snapshot(
        val latest: JSONObject?,
        val devices: JSONArray?,
        val stats: JSONObject?,
        val restarts: JSONObject?,
        val air: JSONObject?,
        val hourly: JSONArray?,
        val server: JSONObject?,
    )

    /**
     * /api/dashboard (#128), then /api/server_status (#260) only if that worked; all null when
     * it fails. Devices, restarts and the server feed the red dot on the header's devices
     * button (#325). Blocking: call it on Dispatchers.IO.
     */
    private fun loadSnapshot(): Snapshot {
        val d = Api.getObject("/api/dashboard")
        return Snapshot(
            latest = d?.optJSONObject("latest_all"),
            devices = d?.optJSONArray("devices"),
            stats = d?.optJSONObject("stats24h_combined"),
            restarts = d?.optJSONObject("restarts"),
            air = d?.optJSONObject("air"),
            hourly = d?.optJSONArray("hourly"),
            server = d?.let { Api.getObject("/api/server_status") },
        )
    }

    private fun loadDashboardData() {
        viewLifecycleOwner.lifecycleScope.launch {
            val snap = withContext(Dispatchers.IO) { loadSnapshot() }
            serverDown = snap.latest == null
            if (!serverDown) lastOkAt = System.currentTimeMillis()
            try {
                render(snap)
            } catch (e: Exception) {
                // Never crash the screen on an unexpected payload
                Log.w(TAG, "render failed", e)
            }
            b.swipeRefresh.isRefreshing = false
        }
    }

    // ---------- rendering ----------

    private fun render(s: Snapshot) {
        val c = cards ?: return
        val devices = Device.list(s.devices)
        s.latest?.let {
            c.room.render(it, s.air)
            c.co2.render(it, s.air)
            c.occupancyNow.render(it)
            c.fridge.render(it, devices)
        }
        s.air?.let { c.pressure.render(it) }
        s.hourly?.let {
            c.hourly.render(it)
            c.fridge.renderToday(it)
        }
        s.stats?.let { c.stats.render(it) }
        // Only when the dashboard loaded: an unreachable server is the offline banner, not a dot
        if (s.devices != null) {
            // Without the ignored ones (#380)
            val issues = DeviceIssues.list(s.devices, s.restarts, s.server)
            val complete = s.restarts != null && s.server != null
            (activity as? MainActivity)?.setDeviceIssues(DeviceIssues.visible(requireContext(), issues, complete).size)
        }
        updateAges()
    }

    private fun updateAges() {
        if (view == null) return
        val now = System.currentTimeMillis()
        renderBanner(now)
        cards?.aged?.forEach { it.updateAge(now) }
    }

    private fun renderBanner(now: Long) {
        b.offlineBanner.visibility = if (serverDown) View.VISIBLE else View.GONE
        if (!serverDown) return
        b.offlineBanner.text = lastOkAt?.let { getString(R.string.offline_banner_since, HomeFormat.age((now - it) / 1000)) }
            ?: getString(R.string.can_t_reach_the_server)
    }

    private fun buildLegend(): CharSequence {
        val ctx = requireContext()
        val items = listOf(R.color.good to "≥60%", R.color.ok to "20–59%", R.color.muted to "1–19%", R.color.faint to "0%")
        return SpannableStringBuilder().apply {
            items.forEachIndexed { i, (color, label) ->
                if (i > 0) append("   ")
                val start = length
                append("■")
                setSpan(ForegroundColorSpan(Levels.color(ctx, color)), start, length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                append(" ").append(label)
            }
            append("   ").append(getString(R.string.legend_hatched_no_data))
        }
    }
}
