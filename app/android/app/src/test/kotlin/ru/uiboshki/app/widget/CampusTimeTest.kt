package ru.uiboshki.app.widget

import java.time.OffsetDateTime
import java.util.TimeZone
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class CampusTimeTest {
    private fun instant(iso: String) = OffsetDateTime.parse(iso).toInstant().toEpochMilli()

    @Test
    fun liveAcrossLocalMidnight() {
        val start = instant("2026-12-27T18:00+03:00")
        val end = instant("2026-12-27T19:30+03:00")
        val now = instant("2026-12-28T01:30+10:00")
        val lesson = WLesson("18:00", "19:30", start, end, "Анализ данных", "А-1")
        val snapshot = Snapshot(now, listOf(WDay("2026-12-27", "", false, listOf(lesson))), null)
        assertEquals(LessonState.Now(lesson, 60), Schedule.state(snapshot, now))
        assertEquals("2026-12-27", Schedule.mskDate(now))
        assertEquals("2026-12-28", Schedule.mskDate(instant("2026-12-28T07:00+10:00")))
        assertNull(Schedule.localClock(start, TimeZone.getTimeZone("Europe/Moscow")))
        assertEquals("28.12 01:00", Schedule.localClock(start, TimeZone.getTimeZone("Asia/Vladivostok")))
    }
}
