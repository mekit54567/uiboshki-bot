import 'package:flutter_test/flutter_test.dart';
import 'package:uiboshki/api/models.dart';
import 'package:uiboshki/screens/today.dart';
import 'package:uiboshki/screens/week.dart';
import 'package:uiboshki/widget_data.dart';

void main() {
  final moscow = DateTime.parse('2026-12-27T18:30:00+03:00');
  final khabarovsk = DateTime.parse('2026-12-28T01:30:00+10:00');
  const east = Duration(hours: 10);
  const due = Deadline(id: 1, subject: 'Практика', dueDate: '2026-12-27', dueTime: '23:59');
  final lesson = Lesson.fromJson({
    'start': '18:00',
    'end': '19:30',
    'start_iso': '2026-12-27T18:00:00+03:00',
    'end_iso': '2026-12-27T19:30:00+03:00',
  });

  test('Ключи расписания меняются в московскую полночь, в 07:00 Хабаровска', () {
    for (final at in [moscow, khabarovsk, DateTime.parse('2026-12-28T06:59:59+10:00')]) {
      final day = campusTime(at);
      expect(iso(day), '2026-12-27');
      expect(iso(mondayOf(day)), '2026-12-21');
      expect(iso(day.add(const Duration(days: 1))), '2026-12-28');
    }
    final midnight = campusTime(DateTime.parse('2026-12-28T07:00:00+10:00'));
    expect(iso(midnight), '2026-12-28');
    expect(iso(mondayOf(midnight)), '2026-12-28');
  });

  test('Пара и срок совпадают с виджетом, относительные часы не сдвигаются', () {
    for (final at in [moscow, khabarovsk]) {
      expect(minutesTo(at, lesson.liveAt(at)!.end), 60);
      expect(minutesTo(at, due.dueAt), 329);
      expect(hotDeadline([due], at)!['due'], due.dueAt.millisecondsSinceEpoch);
      expect(widgetLesson(lesson, iso(campusTime(at)))['sa'], lesson.startAt!.millisecondsSinceEpoch);
    }
    expect(hotDeadline([due], due.dueAt), isNull);
    expect(localCampusTime(lesson.startAt, end: lesson.endAt, offset: east), '28.12 01:00–02:30');
    expect(localCampusTime(due.dueAt, offset: east), '28.12 06:59');
    expect(localCampusTime(moscow, offset: const Duration(hours: 3)), isEmpty);
    expect(localCampusTime(mskAt('2026-12-27', '16:30'), end: mskAt('2026-12-27', '18:00'), offset: east),
        '23:30–28.12 01:00');
  });

  test('Срок без времени действует до 23:59 МСК даже на стыке года', () {
    const d = Deadline(id: 2, subject: 'Курсовая', dueDate: '2026-12-31', dueTime: '');
    expect(d.dueAt, DateTime.parse('2027-01-01T06:59:00+10:00'));
    expect(iso(d.due), '2026-12-31');
  });
}
