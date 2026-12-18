package dev.agentdeck.mobile

import android.content.Context
import android.view.View
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView

fun Context.dp(v: Int) = (v * resources.displayMetrics.density).toInt()

/** Простая вертикальная страница без XML-разметки. */
fun Context.page(block: LinearLayout.() -> Unit): View {
    val col = LinearLayout(this).apply {
        orientation = LinearLayout.VERTICAL
        setPadding(dp(16), dp(16), dp(16), dp(16))
        addView(android.widget.ImageView(context).apply {
            setImageResource(R.drawable.rusk_logo); adjustViewBounds = true; maxHeight = dp(110)
            contentDescription = "RUSK"
        })
        block()
    }
    return ScrollView(this).apply { addView(col); fitsSystemWindows = true }
}

fun LinearLayout.text(t: String, size: Float = 16f): TextView =
    TextView(context).apply { text = t; textSize = size; setPadding(0, context.dp(6), 0, context.dp(6)) }.also { addView(it) }

fun LinearLayout.button(t: String, onClick: () -> Unit): Button =
    Button(context).apply { text = t; setOnClickListener { onClick() } }.also { addView(it) }
