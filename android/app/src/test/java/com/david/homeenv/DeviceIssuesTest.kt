package com.david.homeenv

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

class DeviceIssuesTest {
    @Before fun setUp() = TestTexts.install()

    private fun texts(devices: String? = null, restarts: String? = null, server: String? = null) =
        DeviceIssues.list(devices?.let(::JSONArray), restarts?.let(::JSONObject), server?.let(::JSONObject))
            .map { it.text }

    @Test fun nothingLoadedIsNoIssue() {
        assertTrue(texts().isEmpty())
    }

    @Test fun offlineOnlyForRegistryNodes() {
        val d = """[
            {"device":"a","name":"Main","online":false,"last_seen":"2026-12-01T10:00:00Z"},
            {"device":"old","online":false,"known":false},
            {"device":"b","name":"Fridge","online":true}
        ]"""
        assertEquals(listOf("Main is offline"), texts(devices = d))
        val issue = DeviceIssues.list(JSONArray(d), null, null).single()
        assertEquals("offline:a", issue.key)
        assertEquals("2026-12-01T10:00:00Z", issue.version)
    }

    @Test fun weakWifiBelowTheLimit() {
        val d = """[
            {"device":"a","name":"Main","online":true,"health":{"rssi":-81}},
            {"device":"b","name":"Fridge","online":true,"health":{"rssi":-80}}
        ]"""
        assertEquals(listOf("Main: weak WiFi (-81 dBm)"), texts(devices = d))
    }

    @Test fun restarts() {
        val d = """[{"device":"a","name":"Main","online":true}]"""
        val r = """{
            "a":{"last_24h":3,"last_reason":"poweron","last_restart":"t1"},
            "b":{"last_24h":1,"last_reason":"panic","last_restart":"t2"},
            "c":{"last_24h":1,"last_reason":"poweron","last_restart":"t3"},
            "d":{"last_24h":1,"last_reason":null,"last_restart":"t4"}
        }"""
        // Many restarts, or one with a crash reason; a name from the registry, else the ID
        assertEquals(setOf("Main: 3 restarts in 24 h", "b: panic reset"), texts(devices = d, restarts = r).toSet())
    }

    @Test fun serverChecks() {
        val s = """{
            "backend":{"mqtt_connected":false},
            "backup":{"ok":false,"last":"b1"},
            "offsite":{"ok":null},
            "drill":{"ok":false,"error":"boom"},
            "disk":{"ok":true},
            "certs":[{"target":"api","ok":false,"expires":"x"},{"target":"mqtt","ok":true}]
        }"""
        assertEquals(listOf("Backend: MQTT disconnected", "Backup overdue", "Restore drill failed", "Certificate: api"),
            texts(server = s))
        assertEquals(listOf("Restore drill overdue"), texts(server = """{"drill":{"ok":false,"error":null}}"""))
    }
}
