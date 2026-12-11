package com.david.homeenv

import com.david.homeenv.ui.Txt
import java.io.File
import java.util.Locale
import javax.xml.parsers.DocumentBuilderFactory

/**
 * [Txt] for the JVM tests (#513): the texts of res/values/strings.xml, looked up by the
 * resource ID's name in R.string, so the tests check the real English texts. Follows Android's
 * rules for what the tests need: surrounding quotes kept the spaces, \' and \" are escapes, and
 * the text is a format string only when there are arguments.
 */
object TestTexts {
    private val texts: Map<Int, String> by lazy {
        // Unit tests run with the module (app/) as the working directory
        val xml = File("src/main/res/values/strings.xml")
        val doc = DocumentBuilderFactory.newInstance().newDocumentBuilder().parse(xml)
        val byName = mutableMapOf<String, String>()
        val nodes = doc.getElementsByTagName("string")
        for (i in 0 until nodes.length) {
            val e = nodes.item(i) as org.w3c.dom.Element
            byName[e.getAttribute("name")] = unescape(e.textContent)
        }
        R.string::class.java.fields.mapNotNull { f -> byName[f.name]?.let { f.getInt(null) to it } }.toMap()
    }

    private fun unescape(raw: String): String {
        val t = if (raw.length >= 2 && raw.startsWith("\"") && raw.endsWith("\"")) raw.substring(1, raw.length - 1) else raw
        return t.replace("\\'", "'").replace("\\\"", "\"")
    }

    fun install() {
        Txt.source = { id, args ->
            val text = texts[id] ?: error("no string for id $id")
            if (args.isEmpty()) text else String.format(Locale.US, text, *args)
        }
    }
}
