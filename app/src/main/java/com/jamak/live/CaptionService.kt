package com.jamak.live

import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.graphics.Color
import android.graphics.PixelFormat
import android.graphics.drawable.GradientDrawable
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioPlaybackCaptureConfiguration
import android.media.AudioRecord
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.WindowManager
import android.widget.LinearLayout
import android.widget.TextView
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.IntentCompat
import com.google.mlkit.common.model.DownloadConditions
import com.google.mlkit.nl.translate.TranslateLanguage
import com.google.mlkit.nl.translate.Translation
import com.google.mlkit.nl.translate.Translator
import com.google.mlkit.nl.translate.TranslatorOptions
import org.json.JSONObject
import org.vosk.LibVosk
import org.vosk.LogLevel
import org.vosk.Model
import org.vosk.Recognizer
import java.io.File

/**
 * 자막 서비스.
 *
 *   내부 소리 캡처(AudioPlaybackCapture)
 *     → 기기 내 음성 인식(Vosk, 영어)
 *     → 기기 내 번역(ML Kit, 영어→한국어)
 *     → 다른 앱 위에 떠 있는 자막 창
 *
 * 소리는 기기 밖으로 나가지 않습니다. 인터넷은 번역 모델을 처음 내려받을 때만 씁니다.
 */
class CaptionService : Service() {

    companion object {
        const val ACTION_START = "com.jamak.live.START"
        const val ACTION_STOP = "com.jamak.live.STOP"
        const val EXTRA_RESULT_CODE = "code"
        const val EXTRA_RESULT_DATA = "data"

        @Volatile
        var running = false
            private set

        private const val TAG = "LiveSub"
        private const val CHANNEL_ID = "caption"
        private const val NOTIFICATION_ID = 1
        private const val SAMPLE_RATE = 16000
        private const val MODEL_ASSET_DIR = "model-en"
        private const val MAX_WORDS_SHOWN = 18       // 자막 창에 보여 줄 최대 단어 수
        private const val FORCE_COMMIT_WORDS = 28    // 쉼 없이 이어지는 말을 강제로 끊는 기준
        private const val PARTIAL_TRANSLATE_MS = 1500L
    }

    private val main = Handler(Looper.getMainLooper())

    @Volatile
    private var active = false
    private var projection: MediaProjection? = null
    private var worker: Thread? = null

    private var translator: Translator? = null
    @Volatile
    private var translatorReady = false
    private var requestSeq = 0
    private var shownSeq = 0
    private var lastPartialTranslateAt = 0L

    private var windowManager: WindowManager? = null
    private var overlay: View? = null
    private var koreanView: TextView? = null
    private var englishView: TextView? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> shutdown()
            ACTION_START -> if (!active) start(intent)
            else -> if (!active) stopSelf()
        }
        return START_NOT_STICKY
    }

    private fun start(intent: Intent) {
        active = true
        running = true

        // 안드로이드 14 이상: 화면 공유 권한을 쓰기 전에 반드시 이 종류의 포그라운드 서비스여야 합니다.
        ServiceCompat.startForeground(
            this,
            NOTIFICATION_ID,
            buildNotification(),
            ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION
        )

        try {
            val code = intent.getIntExtra(EXTRA_RESULT_CODE, 0)
            val data = IntentCompat.getParcelableExtra(intent, EXTRA_RESULT_DATA, Intent::class.java)
                ?: error("화면 공유 정보가 없습니다")
            val manager =
                getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
            val mp = manager.getMediaProjection(code, data) ?: error("화면 공유를 시작하지 못했습니다")
            mp.registerCallback(object : MediaProjection.Callback() {
                override fun onStop() {
                    shutdown()
                }
            }, main)
            projection = mp

            showOverlay()
            prepareTranslator()
            worker = Thread({ runPipeline(mp) }, "caption-worker").also { it.start() }
        } catch (t: Throwable) {
            Log.e(TAG, "start failed", t)
            showOverlaySafely()
            setStatus("시작 오류: ${t.message}")
        }
    }

    // ───────────────────────── 소리 캡처 + 음성 인식 ─────────────────────────

    @SuppressLint("MissingPermission") // 권한은 MainActivity에서 확인한 뒤 서비스를 시작합니다.
    private fun runPipeline(mp: MediaProjection) {
        var record: AudioRecord? = null
        var model: Model? = null
        var recognizer: Recognizer? = null
        try {
            setStatus("음성 인식 모델 준비 중… (처음 한 번은 몇 초 걸립니다)")
            LibVosk.setLogLevel(LogLevel.WARNINGS)
            val modelDir = ensureModelOnDisk()
            model = Model(modelDir.absolutePath)
            recognizer = Recognizer(model, SAMPLE_RATE.toFloat())

            val captureConfig = AudioPlaybackCaptureConfiguration.Builder(mp)
                .addMatchingUsage(AudioAttributes.USAGE_MEDIA)
                .addMatchingUsage(AudioAttributes.USAGE_GAME)
                .addMatchingUsage(AudioAttributes.USAGE_UNKNOWN)
                .build()
            val format = AudioFormat.Builder()
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .setSampleRate(SAMPLE_RATE)
                .setChannelMask(AudioFormat.CHANNEL_IN_MONO)
                .build()
            val minBuffer = AudioRecord.getMinBufferSize(
                SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT
            )
            record = AudioRecord.Builder()
                .setAudioFormat(format)
                .setBufferSizeInBytes(maxOf(minBuffer, SAMPLE_RATE)) // 약 0.5초 분량
                .setAudioPlaybackCaptureConfig(captureConfig)
                .build()
            if (record.state != AudioRecord.STATE_INITIALIZED) error("내부 소리 캡처를 열지 못했습니다")
            record.startRecording()

            setStatus("듣는 중… 영어 영상을 재생해 보세요")

            val buffer = ShortArray(SAMPLE_RATE / 5) // 0.2초씩 처리
            var silentSince = SystemClock.elapsedRealtime()
            var silenceHintShown = false
            var gotSpeech = false

            while (active) {
                val n = record.read(buffer, 0, buffer.size)
                if (n <= 0) {
                    if (n < 0) error("소리 읽기 오류 ($n)")
                    continue
                }

                // 소리가 전혀 안 들어오면(전부 0) 안내를 띄웁니다. 캡처가 막힌 앱일 때 생깁니다.
                var hasSound = false
                for (i in 0 until n) {
                    if (buffer[i].toInt() != 0) { hasSound = true; break }
                }
                val now = SystemClock.elapsedRealtime()
                if (hasSound) {
                    silentSince = now
                    silenceHintShown = false
                } else if (!gotSpeech && !silenceHintShown && now - silentSince > 8000) {
                    silenceHintShown = true
                    setStatus("소리가 감지되지 않습니다. 영상을 재생 중인지, 볼륨이 0이 아닌지 확인해 주세요.")
                }

                if (recognizer.acceptWaveForm(buffer, n)) {
                    val text = JSONObject(recognizer.result).optString("text")
                    if (text.isNotBlank()) {
                        gotSpeech = true
                        postFinal(text)
                    }
                } else {
                    val partial = JSONObject(recognizer.partialResult).optString("partial")
                    if (partial.isNotBlank()) {
                        gotSpeech = true
                        if (wordCount(partial) >= FORCE_COMMIT_WORDS) {
                            // 쉬지 않고 말이 이어질 때: 지금까지를 한 문장으로 확정합니다.
                            val text = JSONObject(recognizer.finalResult).optString("text")
                            if (text.isNotBlank()) postFinal(text)
                        } else {
                            postPartial(partial)
                        }
                    }
                }
            }
        } catch (t: Throwable) {
            Log.e(TAG, "pipeline failed", t)
            if (active) setStatus("오류: ${t.javaClass.simpleName}: ${t.message}")
        } finally {
            try { record?.stop() } catch (_: Throwable) {}
            try { record?.release() } catch (_: Throwable) {}
            try { recognizer?.close() } catch (_: Throwable) {}
            try { model?.close() } catch (_: Throwable) {}
        }
    }

    /** APK 안에 든 음성 인식 모델을 앱 저장 공간으로 한 번만 복사합니다. */
    private fun ensureModelOnDisk(): File {
        val target = File(filesDir, MODEL_ASSET_DIR)
        val marker = File(target, ".copied")
        if (marker.exists()) return target
        target.deleteRecursively()
        if (assets.list(MODEL_ASSET_DIR).isNullOrEmpty()) {
            error("앱에 음성 인식 모델이 들어 있지 않습니다 (빌드 문제)")
        }
        copyAssetDir(MODEL_ASSET_DIR, target)
        marker.writeText("ok")
        return target
    }

    private fun copyAssetDir(assetPath: String, target: File) {
        val children = assets.list(assetPath) ?: emptyArray()
        if (children.isEmpty()) {
            // 파일
            target.parentFile?.mkdirs()
            assets.open(assetPath).use { input ->
                target.outputStream().use { output -> input.copyTo(output) }
            }
        } else {
            target.mkdirs()
            for (child in children) copyAssetDir("$assetPath/$child", File(target, child))
        }
    }

    private fun wordCount(s: String): Int = s.trim().split(' ').count { it.isNotEmpty() }

    private fun lastWords(s: String, max: Int): String {
        val words = s.trim().split(' ').filter { it.isNotEmpty() }
        return if (words.size <= max) words.joinToString(" ")
        else "… " + words.takeLast(max).joinToString(" ")
    }

    // ───────────────────────── 번역 + 화면 표시 (메인 스레드) ─────────────────────────

    private fun prepareTranslator() {
        val options = TranslatorOptions.Builder()
            .setSourceLanguage(TranslateLanguage.ENGLISH)
            .setTargetLanguage(TranslateLanguage.KOREAN)
            .build()
        val t = Translation.getClient(options)
        translator = t
        t.downloadModelIfNeeded(DownloadConditions.Builder().build())
            .addOnSuccessListener { translatorReady = true }
            .addOnFailureListener { e ->
                Log.e(TAG, "translation model download failed", e)
                koreanView?.text = "번역 모델을 내려받지 못했습니다. 인터넷 연결을 확인한 뒤 다시 켜 주세요."
            }
    }

    private fun postFinal(text: String) = main.post {
        if (!active) return@post
        englishView?.text = lastWords(text, MAX_WORDS_SHOWN)
        translate(text)
        lastPartialTranslateAt = SystemClock.elapsedRealtime()
    }

    private fun postPartial(text: String) = main.post {
        if (!active) return@post
        englishView?.text = lastWords(text, MAX_WORDS_SHOWN)
        val now = SystemClock.elapsedRealtime()
        if (now - lastPartialTranslateAt >= PARTIAL_TRANSLATE_MS && wordCount(text) >= 4) {
            lastPartialTranslateAt = now
            translate(text)
        }
    }

    private fun translate(text: String) {
        val t = translator ?: return
        if (!translatorReady) {
            koreanView?.text = "번역 모델 내려받는 중… (처음 한 번, 약 30MB)"
            return
        }
        val seq = ++requestSeq
        t.translate(text)
            .addOnSuccessListener { korean ->
                // 늦게 도착한 예전 번역이 최신 번역을 덮어쓰지 않게 합니다.
                if (active && seq > shownSeq) {
                    shownSeq = seq
                    koreanView?.text = korean
                }
            }
            .addOnFailureListener { e -> Log.w(TAG, "translate failed", e) }
    }

    private fun setStatus(message: String) = main.post {
        koreanView?.text = message
        englishView?.text = ""
    }

    // ───────────────────────── 자막 창 ─────────────────────────

    private fun showOverlaySafely() {
        try { showOverlay() } catch (t: Throwable) { Log.e(TAG, "overlay failed", t) }
    }

    @SuppressLint("ClickableViewAccessibility")
    private fun showOverlay() {
        if (overlay != null) return
        val wm = getSystemService(Context.WINDOW_SERVICE) as WindowManager
        val density = resources.displayMetrics.density
        fun dp(v: Int) = (v * density).toInt()

        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(14), dp(10), dp(14), dp(10))
            background = GradientDrawable().apply {
                setColor(Color.argb(200, 0, 0, 0))
                cornerRadius = dp(12).toFloat()
            }
        }
        val ko = TextView(this).apply {
            setTextColor(Color.WHITE)
            textSize = 18f
            maxLines = 3
            text = "준비 중…"
        }
        val en = TextView(this).apply {
            setTextColor(Color.argb(200, 255, 255, 255))
            textSize = 13f
            maxLines = 2
            setPadding(0, dp(4), 0, 0)
        }
        box.addView(ko)
        box.addView(en)

        val params = WindowManager.LayoutParams(
            WindowManager.LayoutParams.MATCH_PARENT,
            WindowManager.LayoutParams.WRAP_CONTENT,
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
            PixelFormat.TRANSLUCENT
        ).apply {
            gravity = Gravity.BOTTOM or Gravity.CENTER_HORIZONTAL
            y = dp(120)
            horizontalMargin = 0.03f
        }

        // 손가락으로 끌어 위아래로 옮기기
        var startY = 0
        var touchY = 0f
        box.setOnTouchListener { _, event ->
            when (event.action) {
                MotionEvent.ACTION_DOWN -> {
                    startY = params.y
                    touchY = event.rawY
                    true
                }
                MotionEvent.ACTION_MOVE -> {
                    // gravity가 BOTTOM이라 위로 끌수록 y가 커집니다.
                    params.y = (startY + (touchY - event.rawY)).toInt().coerceAtLeast(0)
                    try { wm.updateViewLayout(box, params) } catch (_: Throwable) {}
                    true
                }
                else -> true
            }
        }

        wm.addView(box, params)
        windowManager = wm
        overlay = box
        koreanView = ko
        englishView = en
    }

    private fun removeOverlay() {
        val view = overlay ?: return
        try { windowManager?.removeView(view) } catch (_: Throwable) {}
        overlay = null
        koreanView = null
        englishView = null
    }

    // ───────────────────────── 알림 + 종료 ─────────────────────────

    private fun buildNotification(): Notification {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        nm.createNotificationChannel(
            NotificationChannel(CHANNEL_ID, "자막 실행 중", NotificationManager.IMPORTANCE_LOW)
        )
        val stop = PendingIntent.getService(
            this, 0,
            Intent(this, CaptionService::class.java).setAction(ACTION_STOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        val open = PendingIntent.getActivity(
            this, 1,
            Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_caption)
            .setContentTitle("실시간 자막 번역 실행 중")
            .setContentText("끄려면 '중지'를 누르세요")
            .setContentIntent(open)
            .setOngoing(true)
            .addAction(0, "중지", stop)
            .build()
    }

    private fun shutdown() {
        if (!active && !running) {
            stopSelf()
            return
        }
        active = false
        running = false
        main.removeCallbacksAndMessages(null)
        removeOverlay()
        try { projection?.stop() } catch (_: Throwable) {}
        projection = null
        try { translator?.close() } catch (_: Throwable) {}
        translator = null
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    override fun onDestroy() {
        if (active || running) shutdown()
        super.onDestroy()
    }
}
