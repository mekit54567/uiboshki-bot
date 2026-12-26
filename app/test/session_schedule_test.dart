import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:uiboshki/api/models.dart';
import 'package:uiboshki/screens/today.dart';
import 'package:uiboshki/screens/week.dart';
import 'package:uiboshki/theme/app_theme.dart';
import 'package:uiboshki/theme/look.dart';
import 'package:uiboshki/widgets/common.dart' show now;

import 'fake_api.dart';
import 'util.dart';

Map<String, Object?> _lesson(DateTime start, String kind, String title, String place) => {
  'num': 6,
  'start': '18:00',
  'end': '19:30',
  'start_iso': start.toIso8601String(),
  'end_iso': start.add(const Duration(minutes: 90)).toIso8601String(),
  'kind': kind,
  'title': title,
  'room': place,
};

Widget _wrap(Widget child, {required bool fresh}) => AppStyle(
  p: fresh ? Palette.paper : Palette.notebook,
  font: FontChoice.book,
  design2: true,
  look: Look(fresh: fresh),
  child: MaterialApp(home: Scaffold(body: SafeArea(child: child))),
);

void main() {
  setUpAll(loadFonts);
  setUp(() => SharedPreferences.setMockInitialValues({}));

  for (final fresh in [true, false]) {
    testWidgets('Сессия: виды аттестации в карточке и строке (fresh=$fresh)', (t) async {
      t.view.physicalSize = const Size(320, 740);
      t.view.devicePixelRatio = 1;
      addTearDown(t.view.reset);
      final start = DateTime.parse('2027-01-11T18:00:00+03:00');
      final exam = Lesson.fromJson(_lesson(start, 'экзамен', 'Анализ данных', 'ИВЦ-126 (В-78)'));
      final credit = Lesson.fromJson(_lesson(start, 'зачёт', 'Экономика', 'А-17'));
      final consult = Lesson.fromJson(_lesson(start, 'консультация', 'Анализ данных', 'Дистанционно (СДО)'));
      await t.pumpWidget(_wrap(
        Column(children: [
          LessonCard(lesson: exam, at: start.subtract(const Duration(hours: 1))),
          LessonList(lessons: [credit, consult], at: start.subtract(const Duration(hours: 1))),
        ]),
        fresh: fresh,
      ));
      await settle(t);
      expect(find.text('Экзамен'), findsOneWidget);
      expect(find.text('Зачёт'), findsOneWidget);
      expect(find.text('Консультация'), findsOneWidget);
      expect(find.text('18:00'), findsNWidgets(3));
      expect(find.text('ИВЦ-126 (В-78)'), findsOneWidget);
      expect(find.text('Дистанционно (СДО)'), findsOneWidget);
      expect(t.takeException(), isNull);
    });
  }

  testWidgets('Неделя: зачёт с оценкой сохраняет метку и время на узком экране', (t) async {
    t.view.physicalSize = const Size(320, 740);
    t.view.devicePixelRatio = 1;
    addTearDown(t.view.reset);
    SharedPreferences.setMockInitialValues({WeekScreen.viewKey: 'days'});
    final monday = mondayOf(campusTime(now()));
    final wednesday = monday.add(const Duration(days: 2));
    final api = fakeApi(overrides: {
      'GET /api/week?start=${iso(monday)}': {'days': [], 'week': null},
      for (var i = 0; i < 7; i++)
        'GET /api/day?date=${iso(monday.add(Duration(days: i)))}': {
          'lessons': i == 2 ? [{
            ..._lesson(wednesday.add(const Duration(hours: 12, minutes: 40)), 'зачёт с оценкой',
                'Производственная практика', 'кафедра (В-78)'),
            'num': 3,
            'start': '12:40',
            'end': '14:10',
            'groups': 'УИБО-03-24, УИБО-04-24',
          }] : [],
        },
    });
    await t.pumpWidget(_wrap(WeekScreen(api: api), fresh: true));
    await settle(t);
    expect(t.widgetList<DayCell>(find.byType(DayCell)).map((c) => c.dots), [0, 0, 1, 0, 0, 0, 0]);
    await t.tap(find.byKey(ValueKey('day:${iso(wednesday)}')));
    await settle(t);
    expect(find.text('Зачёт с оценкой'), findsOneWidget);
    expect(find.text('Производственная практика'), findsOneWidget);
    expect(find.text('кафедра (В-78)'), findsOneWidget);
    expect(find.text('12:40'), findsOneWidget);
    expect(find.text('14:10'), findsOneWidget);
    expect(find.text('Сессия'), findsNothing);
    expect(t.takeException(), isNull);
  });

  testWidgets('Неделя: один экзамен даёт одну точку, свободные дни без точек', (t) async {
    phone(t);
    SharedPreferences.setMockInitialValues({WeekScreen.viewKey: 'days'});
    final monday = mondayOf(campusTime(now()));
    final api = fakeApi(overrides: {
      'GET /api/week?start=${iso(monday)}': {'days': [], 'week': null},
      for (var i = 0; i < 7; i++)
        'GET /api/day?date=${iso(monday.add(Duration(days: i)))}': {
          'lessons': i == 0 ? [_lesson(monday.add(const Duration(hours: 18)), 'экзамен', 'Анализ данных', 'ИВЦ-126')] : [],
        },
    });
    await t.pumpWidget(_wrap(WeekScreen(api: api), fresh: true));
    await settle(t);
    final dots = t.widgetList<DayCell>(find.byType(DayCell)).map((c) => c.dots);
    expect(dots, [1, 0, 0, 0, 0, 0, 0]);
    // На своей неделе экран начинает с сегодняшнего дня, не с понедельника.
    await t.tap(find.byKey(ValueKey('day:${iso(monday)}')));
    await settle(t);
    expect(find.text('Экзамен'), findsOneWidget);
    expect(find.text('18:00'), findsOneWidget);
    expect(find.text('ИВЦ-126'), findsOneWidget);
    expect(find.text('Сессия'), findsNothing);
    final tuesday = monday.add(const Duration(days: 1));
    await t.tap(find.byKey(ValueKey('day:${iso(tuesday)}')));
    await settle(t);
    expect(find.text('Пар нет'), findsOneWidget);
    expect(find.text('Экзамен'), findsNothing);
    expect(t.takeException(), isNull);
  });
}
