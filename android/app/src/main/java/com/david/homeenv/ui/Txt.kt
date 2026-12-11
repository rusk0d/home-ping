package com.david.homeenv.ui

import androidx.annotation.StringRes

/**
 * String resources for code without a Context (#513): [Levels], [FridgeLimits], DeviceIssues,
 * HomeFormat, Api. HomeEnvApp points [source] at the app's resources when the process starts;
 * the unit tests point it at res/values/strings.xml, so they check the real texts.
 *
 * Like Context.getString: with no [args] the text is used as is ("%" stays "%"), with args it
 * is a format string. Numbers are passed already formatted (Locale.US), as text.
 */
object Txt {
    @Volatile var source: ((id: Int, args: Array<out Any>) -> String)? = null

    fun get(@StringRes id: Int, vararg args: Any): String =
        (source ?: error("Txt.source is not set (HomeEnvApp.onCreate)"))(id, args)
}
