package com.jamak.live

import android.Manifest
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Typeface
import android.media.projection.MediaProjectionManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.view.Gravity
import android.widget.Button
import android.widget.LinearLayout
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.ContextCompat

/**
 * 시작 화면. 필요한 권한 3가지를 차례로 받은 뒤 자막 서비스를 켭니다.
 *  1) 오디오 녹음 + 알림 권한
 *  2) 다른 앱 위에 표시 권한 (자막 창)
 *  3) 화면 공유 동의 (내부 소리를 받기 위한 안드로이드 공식 절차)
 */
class MainActivity : ComponentActivity() {

    private lateinit var button: Button
    private lateinit var status: TextView

    private val permissionLauncher =
        registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) {
            if (hasAudioPermission()) startFlow()
            else status.text = "오디오 권한이 필요합니다. 권한을 허용한 뒤 다시 눌러 주세요."
        }

    private val overlayLauncher =
        registerForActivityResult(ActivityResultContracts.StartActivityForResult()) {
            if (Settings.canDrawOverlays(this)) startFlow()
            else status.text = "'다른 앱 위에 표시' 권한이 필요합니다. 허용한 뒤 다시 눌러 주세요."
        }

    private val projectionLauncher =
        registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
            val data = result.data
            if (result.resultCode == Activity.RESULT_OK && data != null) {
                val intent = Intent(this, CaptionService::class.java)
                    .setAction(CaptionService.ACTION_START)
                    .putExtra(CaptionService.EXTRA_RESULT_CODE, result.resultCode)
                    .putExtra(CaptionService.EXTRA_RESULT_DATA, data)
                ContextCompat.startForegroundService(this, intent)
                status.text = "자막이 켜졌습니다. 이제 유튜브 등에서 영어 영상을 재생해 보세요."
                button.text = "자막 끄기"
            } else {
                status.text = "화면 공유를 허용해야 내부 소리를 받을 수 있습니다."
            }
        }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        val pad = (20 * resources.displayMetrics.density).toInt()
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(pad, pad, pad, pad)
            fitsSystemWindows = true
        }

        root.addView(TextView(this).apply {
            text = "실시간 자막 번역 (시험판)"
            textSize = 22f
            setTypeface(typeface, Typeface.BOLD)
            setPadding(0, pad, 0, pad)
        })

        root.addView(TextView(this).apply {
            text = "영상에서 나오는 영어를 받아 한국어 자막으로 화면 위에 띄웁니다.\n" +
                "이어폰을 끼고 있어도 작동합니다.\n\n" +
                "· 처음 실행하면 번역 모델(약 30MB)을 내려받습니다.\n" +
                "· 화면 공유 창이 뜨면 '전체 화면'을 선택해 주세요.\n" +
                "· 자막 창은 손가락으로 끌어 위아래로 옮길 수 있습니다."
            textSize = 15f
            setLineSpacing(0f, 1.25f)
        })

        button = Button(this).apply {
            text = "자막 켜기"
            textSize = 18f
            setOnClickListener { onButton() }
        }
        root.addView(button, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT
        ).apply { topMargin = pad * 2 })

        status = TextView(this).apply {
            textSize = 15f
            setPadding(0, pad, 0, 0)
        }
        root.addView(status)

        setContentView(root)
    }

    override fun onResume() {
        super.onResume()
        button.text = if (CaptionService.running) "자막 끄기" else "자막 켜기"
    }

    private fun onButton() {
        if (CaptionService.running) {
            startService(
                Intent(this, CaptionService::class.java).setAction(CaptionService.ACTION_STOP)
            )
            button.text = "자막 켜기"
            status.text = "자막을 껐습니다."
        } else {
            startFlow()
        }
    }

    /** 빠진 권한이 있으면 그것부터 요청하고, 다 갖춰지면 화면 공유 동의를 띄웁니다. */
    private fun startFlow() {
        if (!hasAudioPermission()) {
            val wanted = mutableListOf(Manifest.permission.RECORD_AUDIO)
            if (Build.VERSION.SDK_INT >= 33) wanted += Manifest.permission.POST_NOTIFICATIONS
            permissionLauncher.launch(wanted.toTypedArray())
            return
        }
        if (!Settings.canDrawOverlays(this)) {
            status.text = "목록에서 '실시간 자막 번역'을 찾아 허용으로 바꾼 뒤 뒤로 돌아와 주세요."
            overlayLauncher.launch(
                Intent(
                    Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                    Uri.parse("package:$packageName")
                )
            )
            return
        }
        val manager =
            getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
        projectionLauncher.launch(manager.createScreenCaptureIntent())
    }

    private fun hasAudioPermission(): Boolean =
        ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) ==
            PackageManager.PERMISSION_GRANTED
}
