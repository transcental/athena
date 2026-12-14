package dev.transcental.athena

import android.animation.Animator
import android.animation.AnimatorListenerAdapter
import android.app.Activity
import android.content.Context
import android.graphics.Bitmap
import android.graphics.Color
import android.graphics.PorterDuff
import android.graphics.drawable.BitmapDrawable
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import android.view.GestureDetector
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.WindowManager
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import java.io.File
import java.time.Instant
import java.time.Duration
import java.time.LocalDate
import java.time.LocalDateTime
import java.time.LocalTime
import java.time.ZoneId
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter
import java.util.Locale
import java.util.Random
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import kotlin.math.abs
import kotlin.math.roundToInt

class HomeActivity : Activity() {
    private val main = Handler(Looper.getMainLooper())
    private val net = Executors.newSingleThreadScheduledExecutor()
    private val photosNet = Executors.newSingleThreadScheduledExecutor()
    private val decoder = Executors.newSingleThreadExecutor()
    private val inboxThread = Executors.newSingleThreadExecutor()
    /** AiMOR uploads can take minutes, so they get a thread of their own rather than holding up the album. */
    private val aimorThread = Executors.newSingleThreadScheduledExecutor()
    /** Its own thread, so downloading an update never holds up the dashboard's data. */
    private val updates = Executors.newSingleThreadScheduledExecutor()

    private lateinit var configFile: File
    /** The pushed config.json; [config] is this with the hub's frame settings laid over it. */
    @Volatile private var baseConfig: Config = Config.load(File("/nonexistent"))
    @Volatile private var config: Config = baseConfig
    private var configModified = -1L

    private lateinit var immich: Immich
    private val ha = HomeAssistant()
    private val factory = Factory()
    private lateinit var inbox: Inbox
    private lateinit var hub: Hub
    /** Used on [aimorThread] only (and read by the diagnostics page). */
    private lateinit var aimorSync: AimorSync
    /** elapsedRealtime of the last AiMOR run; [aimorThread] only. */
    private var lastAimor = 0L
    private lateinit var updater: Updater

    /** SHA-1s of photos already shown straight from Quick Share, so the album copy isn't pushed to the front again. */
    private val sharedShown = HashSet<String>()

    private lateinit var slides: Array<ImageView>
    private val slideBitmaps = arrayOfNulls<Bitmap>(2)
    private var front = 0
    private var queue = ArrayDeque<Immich.Photo>()
    /** What was shown, for swiping back and forward. */
    private val history = SlideHistory<Immich.Photo>()
    private var preparing = false
    private var slidesShown = 0
    private var statsShown = false

    @Volatile private var dashboardVisible = false
    private var night = false
    /** elapsedRealtime until which a just-shared photo keeps the frame out of night mode. */
    private var wokenUntil = 0L

    // The ambient light sensor, if the frame has one: night mode also comes on in a dark room
    private var sensors: SensorManager? = null
    private var lightSensor: Sensor? = null
    private val roomLight = RoomLight()
    private val drift = Random()

    // Last fetch times, in elapsedRealtime
    private var lastPhotos = 0L
    private var lastStates = 0L
    private var lastCalendars = 0L
    private var lastFactory = 0L
    private var lastSettings = 0L
    private var lastHubCalendar = 0L
    private var lastUpdateCheck = 0L
    private var lastFeedback = 0L

    private val timeFmt = DateTimeFormatter.ofPattern("HH:mm", Locale.UK)
    private val shortDate = DateTimeFormatter.ofPattern("EEE d MMM", Locale.UK)
    private val longDate = DateTimeFormatter.ofPattern("EEEE d MMMM", Locale.UK)
    private val dayFmt = DateTimeFormatter.ofPattern("EEE", Locale.UK)
    private val stampFmt = DateTimeFormatter.ofPattern("EEE d MMM HH:mm", Locale.UK)

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON or WindowManager.LayoutParams.FLAG_FULLSCREEN)
        setContentView(R.layout.activity_home)
        Http.init(this)
        configFile = File(filesDir, "config.json")
        immich = Immich(filesDir)
        inbox = Inbox(filesDir, { file, sha1, from -> main.post { showShared(file, sha1, from) } }, { type, name -> main.post { codeUsed(type, name) } })
        hub = Hub(filesDir)
        aimorSync = AimorSync(cacheFile = File(File(filesDir, "state"), "aimor-sha1.json"))
        updater = Updater(filesDir)
        reloadConfig()

        slides = arrayOf(findViewById(R.id.slideA), findViewById(R.id.slideB))
        raiseLayers()
        setupGestures()
        // The diagnostics page scrolls, and a ScrollView keeps taps from reaching the screen's gesture handler
        findViewById<View>(R.id.diagnosticsText).setOnClickListener { findViewById<View>(R.id.diagnostics).visibility = View.GONE }
        findViewById<View>(R.id.pairButton).setOnClickListener { showPairing() }
        findViewById<View>(R.id.pairNew).setOnClickListener { fetchPairingCode() }
        findViewById<View>(R.id.pairClose).setOnClickListener { hidePairing() }

        net.scheduleWithFixedDelay({ safely("data tick") { dataTick() } }, 0, 20, TimeUnit.SECONDS)
        photosNet.scheduleWithFixedDelay({ safely("photo tick") { photoTick() } }, 2, 60, TimeUnit.SECONDS)
        aimorThread.scheduleWithFixedDelay({ safely("aimor tick") { aimorTick() } }, 3, 1, TimeUnit.MINUTES)
        updates.scheduleWithFixedDelay({ safely("update tick") { updateTick() } }, 10, 60, TimeUnit.SECONDS)
        inboxThread.execute { inbox.run({ config }, ::clockValid) }
        startLightSensor()
        minuteTick.run()
        main.postDelayed(slideTick, 1000)
    }

    override fun onDestroy() {
        sensors?.unregisterListener(lightListener)
        main.removeCallbacksAndMessages(null)
        net.shutdownNow()
        photosNet.shutdownNow()
        aimorThread.shutdownNow()
        decoder.shutdownNow()
        inboxThread.shutdownNow()
        updates.shutdownNow()
        super.onDestroy()
    }

    @Deprecated("Home screen: Back does nothing")
    override fun onBackPressed() {
        if (dashboardVisible) hideDashboard()
    }

    // ---- Config and data -------------------------------------------------------------

    private fun reloadConfig() {
        val modified = if (configFile.exists()) configFile.lastModified() else 0L
        if (modified == configModified) return
        configModified = modified
        try {
            baseConfig = Config.load(configFile)
            applySettings()
            Log.i(TAG, "config loaded (immich=${config.hasImmich} ha=${config.hasHa} factory=${config.hasFactory} hub=${config.hasHub})")
        } catch (e: Exception) {
            Log.w(TAG, "config unreadable", e)
        }
    }

    /** Recomputes [config] from the pushed config and the hub's last good settings. */
    private fun applySettings() {
        val before = config
        val settings = hub.settingsFor(baseConfig.hubUrl)
        val next = if (baseConfig.hasHub && settings != null) baseConfig.withOverrides(settings) else baseConfig
        config = next
        // New entities should show without waiting out the usual interval
        if (next.calendars != before.calendars) lastCalendars = 0L
        if (listOf(next.roomTemperature, next.roomHumidity, next.weather) != listOf(before.roomTemperature, before.roomHumidity, before.weather)) lastStates = 0L
    }

    /** False until NTP has set the clock: the frame has no clock battery and boots in 1969. */
    private fun clockValid() = System.currentTimeMillis() > BuildConfig.BUILD_TIME - 86_400_000L

    private fun dataTick() {
        reloadConfig()
        if (!clockValid()) return
        val now = SystemClock.elapsedRealtime()
        var changed = false
        if (baseConfig.hasHub && due(lastSettings, 300, now)) {
            if (hub.syncSettings(baseConfig)) {
                val before = config
                applySettings()
                val intervalsChanged = before.slideSeconds != config.slideSeconds || before.nightSlideSeconds != config.nightSlideSeconds
                main.post {
                    val wasNight = night
                    updateNight()
                    // A switch between night and day has already set the timer
                    if (intervalsChanged && night == wasNight) rescheduleSlides()
                }
                changed = true
            }
            lastSettings = now
        }
        val c = config
        if (c.hasHa && due(lastStates, if (dashboardVisible) 60 else 300, now)) {
            ha.syncStates(c); lastStates = now; changed = true
        }
        if (c.hasHa && c.calendars.isNotEmpty() && due(lastCalendars, if (dashboardVisible) 300 else 900, now)) {
            ha.syncCalendars(c); lastCalendars = now; changed = true
        }
        if (c.hasFactory && due(lastFactory, if (dashboardVisible) 30 else 300, now)) {
            factory.sync(c); lastFactory = now; changed = true
        }
        if (c.hasHub && due(lastHubCalendar, if (dashboardVisible) 300 else 600, now)) {
            hub.syncCalendar(c); lastHubCalendar = now; changed = true
        }
        if (c.hasHub && due(lastFeedback, 60, now)) {
            hub.syncFeedback(c)?.let { news -> main.post { feedbackNews(news) } }
            lastFeedback = now; changed = true
        }
        if (changed) main.post { refreshText() }
    }

    /**
     * On [aimorThread], checked each minute: the AiMOR app's photos to the hub every 30 minutes, or again a minute later
     * while a backlog is going up.
     */
    private fun aimorTick() {
        val c = config
        val now = SystemClock.elapsedRealtime()
        if (!clockValid() || !c.hasHub || !c.shareAimor || !due(lastAimor, 1800, now) || !aimorSync.available()) return
        val more = aimorSync.sync(c)
        lastAimor = if (more) now - (1800 - 60) * 1000L else now
    }

    private fun photoTick() {
        if (!clockValid() || !config.hasImmich) return
        val now = SystemClock.elapsedRealtime()
        // The album check is one small request, so new photos show up within a couple of minutes
        if (due(lastPhotos, 120, now)) {
            immich.sync(config)
            lastPhotos = now
            val arrived = immich.takeFresh().toMutableList()
            main.post {
                arrived.removeAll { it.sha1.isNotEmpty() && it.sha1 in sharedShown }
                if (arrived.isNotEmpty()) {
                    // Show new photos next, then carry on with the shuffle (not with photos swiped back past)
                    history.dropAhead()
                    arrived.asReversed().forEach { queue.addFirst(it) }
                    if (!night && !dashboardVisible) main.post(slideTick)
                }
                refreshText()
            }
        }
    }

    /** Soon after start, then every 30 minutes; see [Updater]. */
    private fun updateTick() {
        val c = baseConfig
        if (!clockValid() || !c.hasHub) return
        val now = SystemClock.elapsedRealtime()
        if (due(lastUpdateCheck, 1800, now)) {
            updater.check(c)
            lastUpdateCheck = now
        }
    }

    private fun due(last: Long, seconds: Int, now: Long) = last == 0L || now - last >= seconds * 1000L

    private fun refreshSoon() {
        net.execute { safely("refresh") { dataTick() } }
    }

    // ---- Slideshow -------------------------------------------------------------------

    private val slideTick = object : Runnable {
        override fun run() {
            main.removeCallbacks(this)
            nextSlide()
            // At night the photos carry on behind the dimmed night clock, just more slowly
            main.postDelayed(this, (if (night) config.nightSlideSeconds else config.slideSeconds) * 1000L)
        }
    }

    /** Returns whether a photo is on its way. */
    private fun nextSlide(): Boolean {
        if (preparing) return false
        history.removeIf { !it.file.exists() }  // photos that have left the album since
        // After swiping back, forward retraces what was shown before going on with the shuffle
        val photo = history.forward() ?: run {
            if (queue.isEmpty()) queue = ArrayDeque(allPhotos().shuffled())
            queue.removeFirstOrNull()?.also { history.push(it) }
        }
        updateEmptyState()
        if (photo == null) return false
        showPhoto(photo, wentBack = false)
        return true
    }

    /** The photo before the one on screen, from a swipe. */
    private fun previousSlide(): Boolean {
        if (preparing) return false
        history.removeIf { !it.file.exists() }
        val photo = history.back() ?: return false
        showPhoto(photo, wentBack = true)
        return true
    }

    private fun showPhoto(photo: Immich.Photo, wentBack: Boolean) {
        preparing = true
        decoder.execute {
            val bmp = try {
                SlideComposer.compose(photo.file)
            } catch (e: Throwable) {
                Log.w(TAG, "could not compose ${photo.id}", e)
                null
            }
            main.post {
                preparing = false
                // Looked up now, not when the photo was queued, so places found since then show
                if (bmp != null) showSlide(bmp, immich.placeOf(photo.id)) else history.failed(wentBack)
            }
        }
    }

    /** The Immich album, plus photos sent through AiMOR's phone app when mixAimor is on. */
    private fun allPhotos(): List<Immich.Photo> {
        if (!config.mixAimor) return immich.photos
        val aimor = File(AimorSync.FOLDER).listFiles { f -> f.name.endsWith(".jpg", true) || f.name.endsWith(".png", true) }
            ?.map { Immich.Photo("aimor:" + it.name, it) } ?: emptyList()
        return immich.photos + aimor
    }

    /** Fades the new slide in over the current one, which stays opaque underneath. */
    private fun showSlide(bmp: Bitmap, place: String = "") {
        // Finish any fade still running first, so front points at the visible slide
        slides[1 - front].animate().cancel()
        val back = 1 - front
        val incoming = slides[back]
        val outgoing = slides[front]
        incoming.animate().cancel()
        incoming.setImageDrawable(BitmapDrawable(resources, bmp))
        slideBitmaps[back] = bmp
        incoming.alpha = 0f
        incoming.bringToFront()
        slidesShown++
        // Every 5th photo also shows the stats panel at the top
        val noticeUp = findViewById<View>(R.id.shared).visibility == View.VISIBLE
        if (slidesShown % 5 == 0 && !night && !dashboardVisible && !noticeUp) showStats() else hideStats()
        showPlace(place)
        raiseLayers()
        incoming.animate().alpha(1f).setDuration(1500).setListener(object : AnimatorListenerAdapter() {
            override fun onAnimationEnd(animation: Animator) {
                incoming.alpha = 1f
                outgoing.setImageDrawable(null)
                slideBitmaps[front]?.recycle()
                slideBitmaps[front] = null
                front = back
            }
        }).start()
        updateEmptyState()
    }

    /**
     * Keeps the overlay and other layers above the photos. The night clock's scrim sits under the
     * dashboard and captions, so a tap or a new member at night shows them (dimly) rather than through it.
     */
    private fun raiseLayers() {
        listOf(R.id.empty, R.id.place, R.id.calendarCard, R.id.overlay, R.id.stats, R.id.night, R.id.dashboard, R.id.shared, R.id.pairing, R.id.status, R.id.diagnostics)
            .forEach { findViewById<View>(it).bringToFront() }
    }

    /** The place caption for the photo coming in; hidden at night and for photos without one. */
    private fun showPlace(place: String) {
        findViewById<TextView>(R.id.place).apply {
            text = place
            animate().cancel()
            alpha = 0f
        }
        updateOverlays()
        findViewById<TextView>(R.id.place).animate().alpha(1f).setDuration(1500).start()
    }

    /**
     * Which small panels show over the photo: the day clock, the place caption and the calendar card by day, the
     * night clock at night. Under the see-through dashboard none of them do, so they don't show through it.
     */
    private fun updateOverlays() {
        val day = !night && !dashboardVisible
        findViewById<View>(R.id.overlay).visibility = if (day) View.VISIBLE else View.GONE
        findViewById<TextView>(R.id.place).visibility = if (day && !findViewById<TextView>(R.id.place).text.isNullOrEmpty()) View.VISIBLE else View.GONE
        // Only when there's something coming up to show
        val card = day && calendarCardDue() && renderCalendarCard(LocalDateTime.now())
        findViewById<View>(R.id.calendarCard).visibility = if (card) View.VISIBLE else View.GONE
        // INVISIBLE, not GONE, so the drift keeps its size
        findViewById<View>(R.id.nightBlock).visibility = if (dashboardVisible) View.INVISIBLE else View.VISIBLE
    }

    private fun calendarConfigured() = (config.hasHa && config.calendars.isNotEmpty()) || config.hasHub

    private fun calendarCardDue() = calendarConfigured() && CalendarTimes.shows(config.calendarTimes, LocalTime.now())

    /** The events the dashboard and the calendar card show: Home Assistant's calendars and the household's phones. */
    private fun agendaEvents(): List<CalendarEvent> {
        val haOn = config.hasHa && config.calendars.isNotEmpty()
        return Agenda.merge(if (haOn) ha.events else emptyList(), if (config.hasHub) hub.events else emptyList())
    }

    /** The rest of today, and in the evening the start of tomorrow, in the clock panel's style. */
    private var calendarCardKey: Any? = null

    private var calendarCardHasEvents = false

    /** Fills the card; returns whether it has anything to show (the rest of today, or tomorrow's start in the evening). */
    private fun renderCalendarCard(now: LocalDateTime): Boolean {
        val card = findViewById<LinearLayout>(R.id.calendarCard)
        val events = agendaEvents()
        // Rebuilt only when what it shows can have changed, not on every slide
        val key = listOf(now.truncatedTo(java.time.temporal.ChronoUnit.MINUTES), events)
        if (key == calendarCardKey) return calendarCardHasEvents
        calendarCardKey = key
        card.removeAllViews()
        val today = now.toLocalDate()
        val todays = events.filter { it.end.isAfter(now) && it.start.toLocalDate() <= today }.take(4)
        val tomorrows = if (now.hour >= 12) events.filter { it.start.toLocalDate() == today.plusDays(1) }.take(4 - todays.size.coerceAtMost(2)) else emptyList()
        calendarCardHasEvents = todays.isNotEmpty() || tomorrows.isNotEmpty()
        if (todays.isNotEmpty()) {
            card.addView(cardLabel("Today", 22f, 0.75f))
            todays.forEach { card.addView(cardRow(it)) }
        }
        if (tomorrows.isNotEmpty()) {
            card.addView(cardLabel("Tomorrow", 22f, 0.75f, top = if (todays.isEmpty()) 0 else 18))
            tomorrows.forEach { card.addView(cardRow(it)) }
        }
        return calendarCardHasEvents
    }

    private fun cardRow(e: CalendarEvent): View = LinearLayout(this).apply {
        orientation = LinearLayout.HORIZONTAL
        setPadding(0, 10, 0, 0)
        addView(cardLabel(if (e.allDay) "All day" else e.start.format(timeFmt), 26f, 0.75f).apply {
            layoutParams = LinearLayout.LayoutParams(110, LinearLayout.LayoutParams.WRAP_CONTENT)
        })
        addView(cardLabel(e.title ?: "Busy", 26f, 1f).apply {
            maxLines = 1
            ellipsize = android.text.TextUtils.TruncateAt.END
            maxWidth = 420
        })
    }

    /** White text with the same soft shadow as the clock panel. */
    private fun cardLabel(value: String, size: Float, opacity: Float, top: Int = 0) = TextView(this).apply {
        text = value
        textSize = size
        includeFontPadding = false
        setTextColor(Color.WHITE)
        alpha = opacity
        setShadowLayer(6f, 0f, 2f, Color.parseColor("#B3000000"))
        fontFeatureSettings = "tnum"
        setPadding(0, top, 0, 0)
    }

    /** Restarts the slide timer on the current interval (night or day), without changing the photo now. */
    private fun rescheduleSlides() {
        main.removeCallbacks(slideTick)
        main.postDelayed(slideTick, (if (night) config.nightSlideSeconds else config.slideSeconds) * 1000L)
    }

    private fun updateEmptyState() {
        val empty = findViewById<TextView>(R.id.empty)
        val noPhotos = slideBitmaps.all { it == null }
        empty.visibility = if (noPhotos && !dashboardVisible && !night) View.VISIBLE else View.GONE
        empty.text = when {
            !config.hasImmich -> "No photo album set up yet"
            !clockValid() -> "Waiting for the clock to be set…"
            immich.lastError != null && immich.photos.isEmpty() -> "Can't reach the photo album\n${immich.lastError}"
            allPhotos().isNotEmpty() -> ""
            else -> "No photos yet: add some to the shared album"
        }
    }

    // ---- Clocks, night and overlay ---------------------------------------------------

    private val minuteTick = object : Runnable {
        override fun run() {
            refreshText()
            updateNight()
            updateOverlays()
            // After the new text is laid out, so the drift fits its new size
            if (night) findViewById<View>(R.id.night).post { driftNightClock() }
            val ms = System.currentTimeMillis()
            main.postDelayed(this, 60_000 - ms % 60_000 + 50)
        }
    }

    private fun updateNight() {
        // A photo that was just shared gets its full slide first
        if (SystemClock.elapsedRealtime() < wokenUntil) return
        val dark = config.autoNight && roomLight.isDark(SystemClock.elapsedRealtime())
        val isNight = config.isNight(LocalDateTime.now().toLocalTime()) || dark
        if (isNight == night) return
        showNight(isNight)
        // Its size is only known after the next layout
        if (night) findViewById<View>(R.id.night).post { driftNightClock() }
        // Night starts on its own slower rhythm; day starts with a fresh photo
        if (night) rescheduleSlides() else main.post(slideTick)
    }

    /** A tap on the night clock: someone's up, so the photos come back for a while (another tap then opens the dashboard). */
    private fun wakeFromNight() {
        val awake = 15 * 60_000L
        wokenUntil = SystemClock.elapsedRealtime() + awake
        showNight(false)
        main.postDelayed({ updateNight() }, awake + 100)
        main.post(slideTick)
    }

    /** The night clock over dimmed photos at a low backlight, or the normal slideshow. */
    private fun showNight(on: Boolean) {
        night = on
        findViewById<View>(R.id.night).visibility = if (on) View.VISIBLE else View.GONE
        // The night clock replaces the day clock panel, the place caption, the calendar card and the stats
        findViewById<TextView>(R.id.place).apply {
            animate().cancel()
            alpha = 1f
        }
        updateOverlays()
        updateEmptyState()
        if (on) hideStats()
        window.attributes = window.attributes.apply { screenBrightness = if (on) 0.02f else -1f }
    }

    private fun startLightSensor() {
        val manager = getSystemService(Context.SENSOR_SERVICE) as? SensorManager ?: return
        val sensor = manager.getDefaultSensor(Sensor.TYPE_LIGHT) ?: return
        sensors = manager
        lightSensor = sensor
        if (!manager.registerListener(lightListener, sensor, SensorManager.SENSOR_DELAY_NORMAL)) Log.w(TAG, "light sensor did not register")
    }

    private val lightListener = object : SensorEventListener {
        override fun onSensorChanged(event: SensorEvent) {
            val now = SystemClock.elapsedRealtime()
            roomLight.reading(event.values[0], now)
            updateNight()
            // A dark spell counts after a while with no new readings, so check again when it would
            main.removeCallbacks(darkCheck)
            roomLight.msUntilDark(now)?.let { main.postDelayed(darkCheck, it + 50) }
        }

        override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) {}
    }

    private val darkCheck = Runnable { updateNight() }

    /** Nudges the night clock by up to [DRIFT_PX] around the middle: it looks centred, but the dark screen isn't static. */
    private fun driftNightClock() {
        val area = findViewById<View>(R.id.night)
        val block = findViewById<View>(R.id.nightBlock)
        if (area.width == 0 || block.width == 0) return
        val maxX = ((area.width - block.width) / 2f).coerceIn(0f, DRIFT_PX)
        val maxY = ((area.height - block.height) / 2f).coerceIn(0f, DRIFT_PX)
        block.animate().cancel()
        block.animate()
            .translationX((drift.nextFloat() * 2 - 1) * maxX)
            .translationY((drift.nextFloat() * 2 - 1) * maxY)
            .setDuration(4000)
            .start()
    }

    private fun refreshText() {
        val now = ZonedDateTime.now()
        val there = now.withZoneSameInstant(secondZone())
        val outside = ha.weather?.temperature?.let { "${it.roundToInt()}°" } ?: ""

        text(R.id.date, now.format(shortDate))
        text(R.id.time, now.format(timeFmt))
        val inside = ha.room?.value?.let { String.format(Locale.UK, "%.1f°", it) } ?: ""
        text(R.id.inside, inside)
        findViewById<View>(R.id.insideIcon).visibility = if (inside.isEmpty()) View.GONE else View.VISIBLE
        text(R.id.outside, outside)
        val icon = ha.weather?.condition?.let { weatherIcon(it, now.hour) } ?: 0
        findViewById<ImageView>(R.id.outsideIcon).apply {
            if (tag != icon) { setImageResource(icon); tag = icon }
            visibility = if (icon == 0 || outside.isEmpty()) View.GONE else View.VISIBLE
        }
        if (statsShown) renderStats(now, there)

        text(R.id.nightDate, now.format(longDate))
        text(R.id.nightTime, now.format(timeFmt))
        text(R.id.nightSub, "${config.zoneLabel} ${there.format(timeFmt)}")
        text(R.id.nightOutside, outside)
        findViewById<ImageView>(R.id.nightWeatherIcon).apply {
            if (tag != icon) {
                if (icon != 0) setImageResource(icon) else setImageDrawable(null)
                setColorFilter(0xFFBFAD9A.toInt(), PorterDuff.Mode.SRC_IN)
                tag = icon
            }
            visibility = if (icon == 0 || outside.isEmpty()) View.GONE else View.VISIBLE
        }
        val moonAt = Instant.now()
        text(R.id.nightMoon, Moon.phase(moonAt))
        findViewById<MoonView>(R.id.nightMoonIcon).fraction = Moon.fraction(moonAt)

        updateStatus()
        updateEmptyState()
        if (dashboardVisible) renderDashboard(now, there)
    }

    private fun updateStatus() {
        val problems = ArrayList<String>()
        if (!clockValid()) problems += "Clock not set"
        if (config.hasImmich && immich.lastError != null) problems += "Photos offline"
        if (config.hasHa && ha.lastError != null) problems += "Home Assistant offline"
        val status = findViewById<TextView>(R.id.status)
        status.visibility = if (problems.isEmpty()) View.GONE else View.VISIBLE
        status.text = problems.joinToString(" · ")
    }

    // ---- Quick Share ---------------------------------------------------------------

    /** Shows a photo that was just sent with Quick Share, over whatever is on screen. */
    private fun showShared(file: File, sha1: String, from: String?) {
        sharedShown += sha1
        decoder.execute {
            val bmp = try { SlideComposer.compose(file) } catch (e: Throwable) { Log.w(TAG, "shared photo failed", e); null }
            main.post {
                if (bmp == null) return@post
                if (findViewById<View>(R.id.pairing).visibility == View.VISIBLE) return@post  // someone is pairing; don't cover the code
                if (dashboardVisible) hideDashboard()
                findViewById<View>(R.id.diagnostics).visibility = View.GONE
                if (night || SystemClock.elapsedRealtime() < wokenUntil) {
                    // Wake from the night clock for one slide (a second share extends it), then go back to it
                    showNight(false)
                    wokenUntil = maxOf(wokenUntil, SystemClock.elapsedRealtime() + config.slideSeconds * 1000L - 500)
                    main.postDelayed({ updateNight() }, config.slideSeconds * 1000L - 400)
                }
                showSlide(bmp)
                hideStats()
                findViewById<TextView>(R.id.shared).apply {
                    text = if (from != null) "From $from" else "Just shared"
                    animate().cancel()
                    visibility = View.VISIBLE
                    alpha = 0f
                    animate().alpha(1f).setStartDelay(600).setDuration(500).withEndAction {
                        animate().alpha(0f).setStartDelay(8_000).setDuration(800).withEndAction { visibility = View.GONE }.start()
                    }.start()
                }
                // Give the shared photo a full slide before moving on
                main.removeCallbacks(slideTick)
                main.postDelayed(slideTick, config.slideSeconds * 1000L)
            }
        }
    }

    // ---- Pairing -----------------------------------------------------------------------

    private val hidePairingRunnable = Runnable { hidePairing() }

    private fun showPairing() {
        if (!config.hasHub) return
        main.removeCallbacks(hideDashboardRunnable)
        findViewById<View>(R.id.pairing).visibility = View.VISIBLE
        fetchPairingCode()
    }

    private fun fetchPairingCode() {
        text(R.id.pairNote, "Getting a code…")
        net.execute {
            val result = try { Result.success(Pairing.newCode(config)) } catch (e: Exception) { Result.failure(e) }
            main.post {
                result.onSuccess { code ->
                    findViewById<ImageView>(R.id.pairQr).setImageBitmap(Pairing.qr(code.url, 368))
                    text(R.id.pairCode, code.code.chunked(4).joinToString(" "))
                    val until = java.time.Instant.ofEpochMilli(code.expiresAt).atZone(ZoneId.systemDefault()).format(timeFmt)
                    text(R.id.pairNote, "Works once, until $until")
                    main.removeCallbacks(hidePairingRunnable)
                    main.postDelayed(hidePairingRunnable, code.expiresAt - System.currentTimeMillis())
                }.onFailure { text(R.id.pairNote, it.message ?: "Couldn't get a code") }
            }
        }
    }

    /** The code on screen was just used: say who, and take the code away since it no longer works. */
    private fun codeUsed(type: String, name: String?) {
        val message = when (type) {
            "joined" -> "${name ?: "Someone"} joined the household"
            "visitor" -> "A visitor can send photos now"
            else -> return
        }
        val panel = findViewById<View>(R.id.pairing)
        if (panel.visibility == View.VISIBLE) {
            findViewById<ImageView>(R.id.pairQr).setImageDrawable(null)
            text(R.id.pairCode, "")
            text(R.id.pairNote, message)
            main.removeCallbacks(hidePairingRunnable)
            main.postDelayed(hidePairingRunnable, 4_000)
        } else {
            showNotice(message, 6_000)
        }
    }

    private var news: String? = null
    private var newsUntil = 0L

    /** Feedback arrived, or is being built, or shipped. Waits a while for the photos to be all that's showing. */
    private fun feedbackNews(message: String) {
        news = message
        newsUntil = SystemClock.elapsedRealtime() + 15 * 60_000L
        main.removeCallbacks(showNews)
        showNews.run()
    }

    private val showNews = object : Runnable {
        override fun run() {
            val message = news ?: return
            val now = SystemClock.elapsedRealtime()
            val busy = night || now < wokenUntil || dashboardVisible ||
                listOf(R.id.shared, R.id.pairing, R.id.diagnostics).any { findViewById<View>(it).visibility == View.VISIBLE }
            if (busy && now < newsUntil) {
                main.postDelayed(this, 5_000)
                return
            }
            news = null
            if (!busy) showNotice(message, 10_000)
        }
    }

    /** A short line at the top of the screen. */
    private fun showNotice(message: String, ms: Long) {
        hideStats()  // the same spot
        findViewById<TextView>(R.id.shared).apply {
            text = message
            animate().cancel()
            visibility = View.VISIBLE
            alpha = 0f
            animate().alpha(1f).setStartDelay(0).setDuration(400).withEndAction {
                animate().alpha(0f).setStartDelay(ms).setDuration(800).withEndAction { visibility = View.GONE }.start()
            }.start()
        }
    }

    private fun hidePairing() {
        main.removeCallbacks(hidePairingRunnable)
        findViewById<View>(R.id.pairing).visibility = View.GONE
        findViewById<ImageView>(R.id.pairQr).setImageDrawable(null)
        text(R.id.pairCode, "")
        if (dashboardVisible) main.postDelayed(hideDashboardRunnable, config.dashboardSeconds * 1000L)
    }

    // ---- Stats panel (every 5th photo) -----------------------------------------------

    private fun showStats() {
        statsShown = true
        val now = ZonedDateTime.now()
        renderStats(now, now.withZoneSameInstant(secondZone()))
        findViewById<View>(R.id.stats).apply {
            visibility = View.VISIBLE
            animate().alpha(1f).setStartDelay(800).setDuration(600).setListener(null).start()
        }
    }

    private fun hideStats() {
        if (!statsShown) return
        statsShown = false
        val panel = findViewById<View>(R.id.stats)
        panel.animate().alpha(0f).setStartDelay(0).setDuration(600).setListener(object : AnimatorListenerAdapter() {
            override fun onAnimationEnd(animation: Animator) {
                if (!statsShown) panel.visibility = View.GONE
            }
        }).start()
    }

    private fun renderStats(now: ZonedDateTime, there: ZonedDateTime) {
        val box = findViewById<LinearLayout>(R.id.stats)
        box.removeAllViews()
        fun item(label: String, value: String, icon: Int = 0) {
            if (box.childCount > 0) box.addView(View(this).apply {
                setBackgroundColor(0x33FFFFFF)
                layoutParams = LinearLayout.LayoutParams(1, 36).apply { leftMargin = 28; rightMargin = 28 }
            })
            if (icon != 0) box.addView(ImageView(this).apply {
                setImageResource(icon)
                alpha = 0.85f
                layoutParams = LinearLayout.LayoutParams(30, 30).apply { rightMargin = 8 }
            })
            if (label.isNotEmpty()) box.addView(overlayText(label, 20f, 0.7f).apply { letterSpacing = 0.08f; setPadding(0, 0, 10, 0) })
            box.addView(overlayText(value, 30f, 1f))
        }
        item(config.zoneLabel.uppercase(Locale.UK), there.format(timeFmt) + if (there.toLocalDate() != now.toLocalDate()) " " + there.format(dayFmt) else "")
        ha.humidity?.value?.let { item("", "${it.roundToInt()}%", R.drawable.ic_water_drop) }
        ha.weather?.condition?.let { item("", conditionName(it), weatherIcon(it, now.hour)) }
        // The agents and Claude usage stay on the dashboard, not over the photos
    }

    private fun overlayText(value: String, size: Float, alpha: Float) = TextView(this).apply {
        text = value
        textSize = size
        includeFontPadding = false
        setTextColor(Color.WHITE)
        this.alpha = alpha
        fontFeatureSettings = "tnum"
        setShadowLayer(6f, 0f, 2f, 0xB3000000.toInt())
    }

    private fun secondZone(): ZoneId = try { ZoneId.of(config.zoneId) } catch (e: Exception) { ZoneId.of("Europe/London") }

    private fun weatherIcon(condition: String, hour: Int) = when (condition) {
        "sunny" -> R.drawable.ic_sunny
        "clear-night" -> R.drawable.ic_clear_night
        "partlycloudy" -> if (hour in 7..18) R.drawable.ic_partly_cloudy_day else R.drawable.ic_partly_cloudy_night
        "cloudy", "exceptional" -> R.drawable.ic_cloud
        "rainy" -> R.drawable.ic_rainy
        "pouring" -> R.drawable.ic_rainy_heavy
        "snowy" -> R.drawable.ic_weather_snowy
        "snowy-rainy" -> R.drawable.ic_weather_mix
        "fog" -> R.drawable.ic_foggy
        "windy", "windy-variant" -> R.drawable.ic_air
        "lightning", "lightning-rainy" -> R.drawable.ic_thunderstorm
        "hail" -> R.drawable.ic_weather_hail
        else -> R.drawable.ic_cloud
    }

    // ---- Dashboard -------------------------------------------------------------------

    private fun showDashboard() {
        dashboardVisible = true
        hideStats()
        updateOverlays()
        updateEmptyState()
        findViewById<View>(R.id.dashboard).apply { alpha = 0f; visibility = View.VISIBLE; animate().alpha(1f).setDuration(300).setListener(null).start() }
        refreshText()
        refreshSoon()
        main.removeCallbacks(hideDashboardRunnable)
        main.postDelayed(hideDashboardRunnable, config.dashboardSeconds * 1000L)
    }

    private val hideDashboardRunnable = Runnable { hideDashboard() }

    private fun hideDashboard() {
        dashboardVisible = false
        main.removeCallbacks(hideDashboardRunnable)
        val dash = findViewById<View>(R.id.dashboard)
        dash.animate().alpha(0f).setDuration(600).setListener(object : AnimatorListenerAdapter() {
            override fun onAnimationEnd(animation: Animator) {
                if (!dashboardVisible) {
                    dash.visibility = View.GONE
                    updateOverlays()
                    updateEmptyState()
                }
            }
        }).start()
    }

    private fun renderDashboard(now: ZonedDateTime, there: ZonedDateTime) {
        text(R.id.dashTime, now.format(timeFmt))
        text(R.id.dashDate, now.format(longDate))
        text(R.id.dashZoneLabel, config.zoneLabel.uppercase(Locale.UK))
        text(R.id.dashZoneTime, there.format(timeFmt))
        val diffH = Duration.ofSeconds((there.offset.totalSeconds - now.offset.totalSeconds).toLong()).toMinutes() / 60.0
        val diff = (if (diffH >= 0) "+" else "−") + formatHours(abs(diffH))
        text(R.id.dashZoneDiff, diff + if (there.toLocalDate() != now.toLocalDate()) " · " + there.format(dayFmt) else "")

        text(R.id.roomTemp, ha.room?.value?.let { String.format(Locale.UK, "%.1f°", it) } ?: "–")
        text(R.id.roomSub, ha.humidity?.value?.let { "${it.roundToInt()}% humidity" } ?: "")
        text(R.id.outsideTemp, ha.weather?.temperature?.let { "${it.roundToInt()}°" } ?: "–")
        text(R.id.outsideSub, ha.weather?.condition?.let { conditionName(it) } ?: "")

        renderAgenda(now.toLocalDateTime())
        renderFactory()

        val updated = maxOf(ha.lastSync, factory.stats?.fetchedAt ?: 0L, hub.calendarSync)
        text(R.id.dashFooter, if (updated == 0L) "" else "Updated ${minutesAgo(updated)}")
    }

    private fun renderAgenda(now: LocalDateTime) {
        val box = findViewById<LinearLayout>(R.id.agenda)
        box.removeAllViews()
        val today = LocalDate.now()
        val events = agendaEvents()
        val todays = events.filter { it.end.isAfter(now) && (it.start.toLocalDate() <= today) }
        val tomorrows = events.filter { it.start.toLocalDate() == today.plusDays(1) }

        box.addView(label("Today", 22f, muted = true))
        if (!calendarConfigured()) {
            box.addView(label("No calendar set up", 28f, muted = true, top = 16))
            return
        }
        if (todays.isEmpty()) box.addView(label("Nothing else today", 28f, muted = true, top = 16))
        // Names get at most a third of the row, so the title always keeps most of it. Before the
        // first layout the box has no width yet; it is half the screen, less the dashboard padding.
        val namesMax = (if (box.width > 0) box.width else resources.displayMetrics.widthPixels / 2) / 3
        todays.take(6).forEach { box.addView(eventRow(it, now, namesMax)) }
        if (tomorrows.isNotEmpty()) {
            box.addView(label("Tomorrow", 22f, muted = true, top = 24))
            tomorrows.take(3).forEach { box.addView(eventRow(it, now, namesMax)) }
        }
    }

    private fun eventRow(e: CalendarEvent, now: LocalDateTime, namesMax: Int): View {
        val row = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, 16, 0, 0)
        }
        val current = !e.allDay && !e.start.isAfter(now) && e.end.isAfter(now)
        if (e.people.isEmpty()) {
            row.addView(View(this).apply {
                setBackgroundColor(if (current) Color.parseColor("#F2B84B") else Color.TRANSPARENT)
                layoutParams = LinearLayout.LayoutParams(4, 40).apply { rightMargin = 12 }
            })
        } else {
            // Each person's colour, split when the event is several people's
            val bar = LinearLayout(this).apply {
                orientation = LinearLayout.VERTICAL
                layoutParams = LinearLayout.LayoutParams(6, 40).apply { rightMargin = 10 }
            }
            e.people.forEach { p ->
                bar.addView(View(this).apply {
                    setBackgroundColor(Color.parseColor(p.colour))
                    layoutParams = LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f)
                })
            }
            row.addView(bar)
        }
        // The colours take the bar, so a current household event shows by its time not being muted
        row.addView(label(if (e.allDay) "All day" else e.start.format(timeFmt), 26f, muted = !(current && e.people.isNotEmpty())).apply {
            layoutParams = LinearLayout.LayoutParams(120, LinearLayout.LayoutParams.WRAP_CONTENT)
        })
        row.addView(label(e.title ?: "Busy", 30f).apply {
            maxLines = 1
            ellipsize = android.text.TextUtils.TruncateAt.END
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        })
        if (e.people.isNotEmpty()) {
            row.addView(label(Agenda.peopleLabel(e.people), 24f, muted = true).apply {
                maxLines = 1
                ellipsize = android.text.TextUtils.TruncateAt.END
                maxWidth = namesMax
                setPadding(16, 0, 0, 0)
                layoutParams = LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT)
            })
        }
        return row
    }

    private fun renderFactory() {
        val box = findViewById<LinearLayout>(R.id.factory)
        box.removeAllViews()
        box.addView(label("Software factory", 22f, muted = true))
        // What the feedback agent is building; one item gets two lines, more get one each
        val building = if (config.hasHub) hub.feedback.orEmpty().filter { it.status == "building" }.take(2) else emptyList()
        building.forEach {
            box.addView(label(if (it.note.isEmpty()) "Building some feedback" else "Building: ${it.note}", 22f, top = 10).apply {
                maxLines = if (building.size == 1) 2 else 1
                ellipsize = android.text.TextUtils.TruncateAt.END
            })
        }
        if (!config.hasFactory) {
            box.addView(label("Not connected yet", 28f, muted = true, top = 16))
            return
        }
        val s = factory.stats
        if (s == null) {
            box.addView(label(factory.lastError?.let { "Can't reach pictor" } ?: "Loading…", 28f, muted = true, top = 16))
            return
        }
        val counts = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; setPadding(0, 12, 0, 8) }
        counts.addView(count(s.working, "running", "#6CCB8F"))
        counts.addView(count(s.waiting, "waiting", if (s.waiting > 0) "#F2B84B" else "#9AA3AF"))
        counts.addView(count(s.idle, "idle", "#9AA3AF"))
        box.addView(counts)
        s.agents.filter { it.status != "idle" }.take(if (building.isEmpty()) 4 else 2).forEach { a ->
            val colour = when (a.status) {
                "running", "initializing" -> "#6CCB8F"
                "error" -> "#EF6B6B"
                else -> "#F2B84B"
            }
            box.addView(label("●  ${a.project}  ·  ${formatDuration(a.sinceS)}", 24f, top = 6).apply { setTextColor(Color.parseColor(colour)) })
        }
        if (s.windows.isNotEmpty()) {
            box.addView(label(s.windows.joinToString("   ") { "${it.label} ${it.usedPct}%" }, 24f, top = 16))
        }
        val health = listOfNotNull(
            s.tempC?.let { "${it.roundToInt()}°C" },
            s.cpuPct?.let { "CPU ${it.roundToInt()}%" },
            s.memUsedPct?.let { "RAM $it%" },
            if (s.undervoltage) "undervoltage" else null,
        )
        if (health.isNotEmpty()) box.addView(label("pictor  " + health.joinToString(" · "), 20f, muted = true, top = 12))
    }

    private fun count(n: Int, what: String, colour: String): View {
        val col = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        col.addView(label(n.toString(), 52f).apply { setTextColor(Color.parseColor(colour)) })
        col.addView(label(what, 20f, muted = true))
        return col
    }

    // ---- Gestures and diagnostics ----------------------------------------------------

    private fun setupGestures() {
        val detector = GestureDetector(this, object : GestureDetector.SimpleOnGestureListener() {
            override fun onDown(e: MotionEvent) = true

            override fun onSingleTapUp(e: MotionEvent): Boolean {
                val diag = findViewById<View>(R.id.diagnostics)
                when {
                    diag.visibility == View.VISIBLE -> diag.visibility = View.GONE
                    dashboardVisible -> hideDashboard()
                    night -> wakeFromNight()
                    else -> showDashboard()
                }
                return true
            }

            override fun onFling(e1: MotionEvent?, e2: MotionEvent, vx: Float, vy: Float): Boolean {
                if (abs(vx) > abs(vy) && !dashboardVisible && !night) {
                    // Finger moving left brings the next photo in, moving right the previous one; either way it gets a full slide
                    if (if (vx < 0) nextSlide() else previousSlide()) rescheduleSlides()
                }
                return true
            }

            override fun onLongPress(e: MotionEvent) {
                showDiagnostics()
            }
        })
        findViewById<View>(R.id.root).setOnTouchListener { _, ev -> detector.onTouchEvent(ev) }
    }

    private fun showDiagnostics() {
        val c = config
        val rt = Runtime.getRuntime()
        val lines = listOf(
            "athena ${BuildConfig.VERSION_NAME} (${BuildConfig.VERSION_CODE})",
            "clock valid: ${clockValid()}   now: ${ZonedDateTime.now()}",
            "config: ${if (configFile.exists()) "loaded" else "missing (${configFile.path})"}",
            "  immich=${c.hasImmich} ha=${c.hasHa} factory=${c.hasFactory} hub=${c.hasHub} mixAimor=${c.mixAimor}",
        ) + settingsDiagnostics() + listOf(
            "photos: ${immich.photos.size} cached (${allPhotos().size} in rotation), last sync ${ago(immich.lastSync)}, error: ${immich.lastError ?: "none"}",
            "home assistant: last sync ${ago(ha.lastSync)}, ${ha.events.size} events, error: ${ha.lastError ?: "none"}",
            "factory: ${factory.stats?.let { "ok ${ago(it.fetchedAt)}" } ?: "no data"}, error: ${factory.lastError ?: "none"}",
            "hub inbox: ${if (c.hasHub) (if (inbox.connected) "connected" else "not connected") else "not set up"}, error: ${inbox.lastError ?: "none"}",
            "hub calendar: ${if (c.hasHub) "last sync ${ago(hub.calendarSync)}, ${hub.events.size} events from ${hub.calendarPeople} people" else "not set up"}, error: ${hub.calendarError ?: "none"}",
            "aimor to hub: ${aimorDiagnostics(c)}, error: ${aimorSync.lastError ?: "none"}",
            updateDiagnostics(c),
            "light sensor: ${lightDiagnostics()}",
            "memory: ${(rt.totalMemory() - rt.freeMemory()) / 1048576} MiB used of ${rt.maxMemory() / 1048576} MiB",
            "",
            "Tap to close.",
        )
        text(R.id.diagnosticsText, lines.joinToString("\n"))
        findViewById<View>(R.id.diagnostics).visibility = View.VISIBLE
    }

    private fun aimorDiagnostics(c: Config): String = when {
        !c.hasHub -> "hub not set up"
        !c.shareAimor -> "off (display.shareAimor)"
        !aimorSync.available() -> "no ${aimorSync.folder.path}"
        else -> "last sync ${ago(aimorSync.lastSync)}, ${aimorSync.count} photos, ${aimorSync.uploaded} uploaded since start, ${aimorSync.waiting} waiting"
    }

    private fun lightDiagnostics(): String {
        val sensor = lightSensor ?: return "none (night mode follows the hours only)"
        val now = SystemClock.elapsedRealtime()
        val reading = roomLight.lux?.let { String.format(Locale.UK, "%.1f lux", it) } ?: "no reading yet"
        val state = when {
            !config.autoNight -> "auto night off in config.json"
            !roomLight.trusted(now) -> "not trusted (no lit-room reading in the last 36 h)"
            roomLight.isDark(now) -> "room dark"
            else -> "not dark (or no reading for 3 h)"
        }
        return "${sensor.name}, $reading, $state"
    }

    private fun updateDiagnostics(c: Config): String {
        val running = "running ${BuildConfig.VERSION_CODE}"
        if (!c.hasHub) return "update: $running, not set up (no hub)"
        val newest = updater.newest?.let { "${it.versionCode} (${it.versionName})" } ?: "none seen"
        return "update: $running, newest $newest, ${updater.state}, last check ${ago(updater.lastCheck)}, error: ${updater.lastError ?: "none"}"
    }

    /** Where each frame setting came from: the hub (admins, via the web dashboard) or config.json. */
    private fun settingsDiagnostics(): List<String> {
        if (!baseConfig.hasHub) return listOf("frame settings: all from config.json (hub not set up)")
        val c = config
        val settings = hub.settingsFor(baseConfig.hubUrl)
        val parsed = settings?.let { FrameSettings.parse(it) }
        val status = when {
            settings == null -> "none from the hub yet"
            hub.settingsCached -> "saved copy from ${stamp(hub.settingsAt)}, hub not reached since start"
            else -> "fetched ${ago(hub.settingsAt)}"
        }
        val (fromHub, fromConfig) = FrameSettings.FIELDS.partition { parsed?.values?.containsKey(it) == true }
        fun list(keys: List<String>) = keys.joinToString(", ") { "$it=${FrameSettings.show(c, it)}" }.ifEmpty { "none" }
        return listOfNotNull(
            "frame settings: $status, error: ${hub.settingsError ?: "none"}",
            "  from hub: ${list(fromHub)}",
            "  from config.json: ${list(fromConfig)}",
            parsed?.invalid?.takeIf { it.isNotEmpty() }?.let { "  ignored (invalid on the hub): ${it.joinToString(", ")}" },
        )
    }

    // ---- Helpers ---------------------------------------------------------------------

    private fun stamp(ms: Long) =
        if (ms == 0L) "unknown time" else java.time.Instant.ofEpochMilli(ms).atZone(ZoneId.systemDefault()).format(stampFmt)

    private fun text(id: Int, value: String) {
        val v = findViewById<TextView>(id)
        if (v.text.toString() != value) v.text = value
    }

    private fun label(value: String, size: Float, muted: Boolean = false, top: Int = 0) = TextView(this).apply {
        text = value
        textSize = size
        includeFontPadding = false
        setTextColor(Color.parseColor(if (muted) "#9AA3AF" else "#ECEFF4"))
        fontFeatureSettings = "tnum"
        setPadding(0, top, 0, 0)
    }

    private fun minutesAgo(ms: Long): String {
        val m = (System.currentTimeMillis() - ms) / 60_000
        return if (m < 1) "just now" else "$m min ago"
    }

    private fun ago(ms: Long) = if (ms == 0L) "never" else minutesAgo(ms)

    private fun formatHours(h: Double) = if (h % 1.0 == 0.0) "${h.toInt()}h" else String.format(Locale.UK, "%.1fh", h)

    private fun formatDuration(s: Long) = when {
        s < 3600 -> "${s / 60}m"
        s < 48 * 3600 -> "${s / 3600}h ${(s % 3600) / 60}m"
        else -> "${s / 86400}d"
    }

    private fun conditionName(c: String) = when (c) {
        "clear-night" -> "Clear"
        "cloudy" -> "Cloudy"
        "exceptional" -> "Unusual weather"
        "fog" -> "Fog"
        "hail" -> "Hail"
        "lightning", "lightning-rainy" -> "Thunderstorms"
        "partlycloudy" -> "Partly cloudy"
        "pouring" -> "Heavy rain"
        "rainy" -> "Rain"
        "snowy" -> "Snow"
        "snowy-rainy" -> "Sleet"
        "sunny" -> "Sunny"
        "windy", "windy-variant" -> "Windy"
        else -> c
    }

    private inline fun safely(what: String, block: () -> Unit) {
        try {
            block()
        } catch (e: Throwable) {
            Log.e(TAG, "$what failed", e)
        }
    }

    companion object {
        private const val TAG = "athena"
        /** A 40 px box, the frame being 1 px per dp. */
        private const val DRIFT_PX = 20f
    }
}
