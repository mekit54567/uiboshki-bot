// Виджеты рабочего стола (второй круг дизайна, 12.10): снимок для виджета
// из «Сегодня» и «Сдать», и что при выключенном новом дизайне он стирается.
import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:uiboshki/api/api.dart';
import 'package:uiboshki/api/models.dart';
import 'package:uiboshki/main.dart';
import 'package:uiboshki/screens/look_screen.dart';
import 'package:uiboshki/screens/today.dart';
import 'package:uiboshki/theme/app_theme.dart';
import 'package:uiboshki/widget_data.dart';
import 'package:uiboshki/widgets/common.dart' show now;

import 'fake_api.dart';
import 'util.dart';

/// Канал к телефону понарошку: что писали и стирали, сколько виджетов «стоит».
class FakeSink implements WidgetSink {
  final ops = <String>[];
  final saved = <Map<String, dynamic>>[];
  final int widgets;
  FakeSink({this.widgets = 0});

  @override
  Future<void> save(String json) async {
    ops.add('save');
    saved.add(jsonDecode(json) as Map<String, dynamic>);
  }

  @override
  Future<void> clear() async => ops.add('clear');

  @override
  Future<int> installed() async => widgets;
}

Map<String, Object?> meta(bool on) => {
  'GET /api/meta': {
    'api': 1,
    'server': '5.79.0',
    'min_client': {'web': '0.0.0', 'android': '0.0.0', 'ios': '0.0.0'},
    'login': ['telegram'],
    'features': {'groups': true, 'sessions': true, 'offline': true, 'design2': on},
    'links': {'bot': 'https://t.me/UiboshkiBot'},
  },
};

int ms(String isoTime) => DateTime.parse(isoTime).millisecondsSinceEpoch;

/// «Сегодня» из записи стенда (четверг 8 октября, пять пар).
TodayData demoToday() {
  final j = demoFixtures()['GET /api/today'] as Map<String, dynamic>;
  return TodayData(
    [for (final l in j['lessons'] as List) Lesson.fromJson(Map<String, dynamic>.from(l))],
    Lesson.fromJson(Map<String, dynamic>.from(j['tomorrow_first'])),
    const [],
    '',
  );
}

void main() {
  test('блок пар (военка) — по паре на запись, «до конца» — текущей пары', () {
    final l = militaryBlock();
    final day = widgetDay('2026-10-08', [l]);
    final list = day['l'] as List;
    expect(list.length, 4);
    expect(
      [for (final x in list) '${(x as Map)['s']}–${x['e']} ${x['n']}/${x['of']}'],
      ['09:00–10:30 1/4', '10:40–12:10 2/4', '12:40–14:10 3/4', '14:20–15:50 4/4'],
    );
    expect((list.first as Map)['be'], '15:50');
    expect(day['h'], 'ЧТ, 8 ОКТ · 4 ПАРЫ');
    // 09:10 — до конца первой пары 80 минут, а не 400; 10:35 — перемена до второй
    final a = l.liveAt(DateTime.parse('2026-10-08T09:10:00+03:00'))!;
    expect(
      (a.index, a.of, a.pause, a.end.difference(DateTime.parse('2026-10-08T09:10:00+03:00')).inMinutes),
      (1, 4, false, 80),
    );
    final b = l.liveAt(DateTime.parse('2026-10-08T10:35:00+03:00'))!;
    expect((b.index, b.pause), (2, true));
    expect(l.liveAt(DateTime.parse('2026-10-08T16:00:00+03:00')), isNull);
  });

  late WidgetSink? real;
  setUp(() {
    real = HomeWidgets.sink;
    SharedPreferences.setMockInitialValues({'uib_toured': true});
  });
  tearDown(() async {
    await HomeWidgets.clear(); // память «последних пар» между тестами не тянем
    HomeWidgets.sink = real;
  });

  test('снимок из «Сегодня»: пары с моментами, кабинет без корпуса, завтра — первая пара', () {
    final at = DateTime.parse('2026-10-08T10:07:00+03:00');
    final snap = widgetSnapshot(at: at, date: '2026-10-08', data: demoToday());
    expect(snap['v'], widgetSnapshotVersion);
    expect(snap['at'], at.millisecondsSinceEpoch);
    final days = snap['days'] as List;
    expect(days, hasLength(2));
    final today = days[0] as Map;
    expect(today['d'], '2026-10-08');
    expect(today['h'], 'ЧТ, 8 ОКТ · 5 ПАР');
    expect(today['part'], isFalse);
    final first = (today['l'] as List).first as Map;
    expect(first, {
      's': '09:00',
      'e': '10:30',
      'sa': ms('2026-10-08T09:00:00+03:00'),
      'ea': ms('2026-10-08T10:30:00+03:00'),
      't': 'Моделирование бизнес-процессов',
      'r': 'А-17',
      'k': 'лекция',
    });
    final tomorrow = days[1] as Map;
    expect(tomorrow['d'], '2026-10-09');
    expect(tomorrow['h'], 'ПТ, 9 ОКТ'); // знаем только первую пару — без счёта
    expect(tomorrow['part'], isTrue);
    expect(((tomorrow['l'] as List).single as Map)['r'], 'А-332');
    // уходит в канал строкой JSON
    expect(jsonDecode(jsonEncode(snap)), isA<Map>());
  });

  test('завтра целиком, если догрузили; пар нет — так и пишем', () {
    final data = demoToday();
    final at = DateTime.parse('2026-10-08T10:07:00+03:00');
    final full = widgetSnapshot(
      at: at,
      date: '2026-10-08',
      data: data,
      tomorrow: [data.tomorrowFirst!, data.lessons[4]],
    );
    expect(((full['days'] as List)[1] as Map)['h'], 'ПТ, 9 ОКТ · 2 ПАРЫ');
    expect(((full['days'] as List)[1] as Map)['part'], isFalse);
    final empty = widgetSnapshot(at: at, date: '2026-10-08', data: TodayData(const [], null, const [], ''));
    expect(((empty['days'] as List)[0] as Map)['h'], 'ЧТ, 8 ОКТ · ПАР НЕТ');
    expect(((empty['days'] as List)[1] as Map)['h'], 'ПТ, 9 ОКТ · ПАР НЕТ');
    expect(((empty['days'] as List)[1] as Map)['part'], isFalse);
    // месяц и год переходят
    expect(nextDate('2026-12-31'), '2027-01-01');
  });

  test('без start_iso время пары — по Москве; отменённых пар на виджете нет', () {
    const l = Lesson(
      start: '10:40',
      end: '12:10',
      title: 'Анализ данных',
      kind: 'практика',
      room: '',
      teacher: '',
      status: '',
    );
    expect(widgetLesson(l, '2026-10-08')['sa'], ms('2026-10-08T10:40:00+03:00'));
    expect(widgetLesson(l, '2026-10-08')['ea'], ms('2026-10-08T12:10:00+03:00'));
    const gone = Lesson(
      start: '12:40',
      end: '14:10',
      title: 'X',
      kind: '',
      room: '',
      teacher: '',
      status: '',
      cancelled: true,
    );
    expect(widgetDay('2026-10-08', [l, gone])['l'], hasLength(1));
  });

  test('горящий срок: ближайший несданный, не прошедший, до трёх суток', () {
    final at = DateTime.parse('2026-10-08T10:00:00+03:00');
    Deadline d(int id, String s, String date, String time, {bool done = false}) =>
        Deadline(id: id, subject: s, dueDate: date, dueTime: time, done: done);
    final list = [
      d(1, 'Тест 2 · Учетная деятельность (Зач)', '2026-10-01', '18:00'), // прошёл
      d(2, 'Практика 2 · Анализ данных (Экз)', '2026-10-08', '23:00', done: true), // сдан
      d(3, 'Лаба 3 · Архитектура предприятия', '2026-10-08', '23:00'),
      d(4, 'Реферат', '2026-10-09', ''),
      d(5, 'Курсовая', '2026-10-20', '12:00'), // далеко
    ];
    expect(hotDeadline(list, at), {'t': 'Лаба 3', 'due': ms('2026-10-08T23:00:00+03:00')});
    expect(hotDeadline(list.sublist(3), at), {'t': 'Реферат', 'due': ms('2026-10-09T23:59:00+03:00')});
    expect(hotDeadline([list[0], list[1], list[4]], at), isNull);
  });

  testWidgets('новый дизайн включён — «Сегодня» пишет снимок; виджет стоит — догружает завтра', (t) async {
    phone(t);
    final sink = HomeWidgets.sink = FakeSink(widgets: 1);
    final requests = <String>[];
    await t.pumpWidget(
      UiboApp(
        api: fakeApi(overrides: meta(true), requests: requests),
        design2: true,
      ),
    );
    await settle(t);
    expect(sink.ops, isNotEmpty);
    expect(sink.ops.last, 'save');
    final snap = sink.saved.last;
    final days = snap['days'] as List;
    expect((days[0] as Map)['d'], '2026-10-08');
    expect((days[0] as Map)['l'], hasLength(5));
    expect(requests, contains('GET /api/day?date=2026-10-09'));
    expect((days[1] as Map)['part'], isFalse); // завтра целиком
  });

  testWidgets('виджета нет — за завтра не ходим, только первая пара', (t) async {
    phone(t);
    final sink = HomeWidgets.sink = FakeSink();
    await t.pumpWidget(UiboApp(api: fakeApi(overrides: meta(true)), design2: true));
    await settle(t);
    expect(sink.ops.last, 'save');
    expect(((sink.saved.last['days'] as List)[1] as Map)['part'], isTrue);
  });

  testWidgets('сервер выключил новый дизайн — снимок стирается и не пишется', (t) async {
    phone(t);
    SharedPreferences.setMockInitialValues({'uib_toured': true, 'uib_design2': false});
    final sink = HomeWidgets.sink = FakeSink(widgets: 1);
    await t.pumpWidget(UiboApp(api: fakeApi(overrides: meta(false))));
    await settle(t);
    expect(sink.ops, contains('clear'));
    expect(sink.saved, isEmpty);
    // и «Сдать» тоже ничего не пишет
    await HomeWidgets.fromDeadlines([
      Deadline(id: 1, subject: 'Лаба', dueDate: iso(campusTime(now()).add(const Duration(days: 1))), dueTime: '12:00'),
    ]);
    expect(sink.saved, isEmpty);
  });

  testWidgets('выключили, пока приложение работало: последнее — стирание', (t) async {
    phone(t);
    SharedPreferences.setMockInitialValues({'uib_toured': true, 'uib_design2': true});
    final sink = HomeWidgets.sink = FakeSink();
    await t.pumpWidget(UiboApp(api: fakeApi(overrides: meta(false)), design2: true));
    await settle(t);
    expect(sink.ops.last, 'clear');
  });

  test('«Сдать» без известных пар снимок не пишет, с ними — обновляет срок', () async {
    final sink = HomeWidgets.sink = FakeSink();
    final soon = campusTime(now()).add(const Duration(hours: 5));
    final hm = '${soon.hour.toString().padLeft(2, '0')}:00';
    final dl = Deadline(
      id: 3,
      subject: 'Лаба 3 · Архитектура предприятия',
      dueDate: iso(soon),
      dueTime: hm,
    );
    await HomeWidgets.fromDeadlines([dl]);
    expect(sink.ops, isEmpty);
    await HomeWidgets.fromToday(fakeApi(), '2026-10-08', demoToday());
    expect(sink.saved.last['dl'], isNull);
    await HomeWidgets.fromDeadlines([dl]);
    expect((sink.saved.last['dl'] as Map)['t'], 'Лаба 3');
    expect((sink.saved.last['days'] as List), hasLength(2));
  });

  testWidgets('«Сдать» успел снять срок, пока экран «Сегодня» ждёт расписание', (t) async {
    phone(t);
    final sink = HomeWidgets.sink = FakeSink();
    final day = Completer<http.Response>();
    final due = iso(campusTime(now()).add(const Duration(days: 1)));
    final api = Api(
      client: MockClient((req) async {
        if (req.url.path.endsWith('/day')) return day.future;
        if (req.url.path.endsWith('/today')) {
          final body = {
            'lessons': [],
            'deadlines': {
              'soon': [
                {'id': 42, 'subject': 'Старый срок', 'due_date': due, 'due_time': '15:00'},
              ],
            },
          };
          return http.Response.bytes(utf8.encode(jsonEncode(body)), 200);
        }
        return http.Response('{}', 200);
      }),
    )..token = 'test-token';
    await t.pumpWidget(
      AppStyle(
        p: Palette.depth,
        font: FontChoice.book,
        child: MaterialApp(
          home: Scaffold(body: TodayScreen(api: api)),
        ),
      ),
    );
    await settle(t);
    expect(await Api.fromCache(() => api.get('/today')), isNotNull);
    expect(sink.saved, isEmpty);
    await HomeWidgets.fromDeadlines([]);
    day.complete(http.Response('{"lessons":[]}', 200));
    await settle(t);
    expect(sink.saved.single['dl'], isNull);
  });

  // Пока «Сегодня» ждёт расписание на завтра, другая вкладка уже получила новые данные.
  Future<FakeSink> slowTomorrow(Future<void> Function(Deadline old) refresh) async {
    final sink = HomeWidgets.sink = FakeSink(widgets: 1);
    final started = Completer<void>();
    final answer = Completer<http.Response>();
    final api = Api(
      client: MockClient((req) {
        expect(req.url.path, '/api/v1/day');
        started.complete();
        return answer.future;
      }),
    )..token = 'test-token';
    final data = demoToday();
    final date = iso(campusTime(now()).add(const Duration(days: 1)));
    final old = Deadline(id: 1, subject: 'Прежний срок', dueDate: date, dueTime: '12:00');
    final pending = HomeWidgets.fromToday(api, '2026-10-08', TodayData(data.lessons, data.tomorrowFirst, [old], ''));
    try {
      await started.future.timeout(const Duration(seconds: 3));
      await refresh(old);
    } finally {
      answer.complete(http.Response('{"lessons":[]}', 200));
      await pending;
    }
    return sink;
  }

  test('ответ на завтра дополняет пары, но не возвращает снятый срок', () async {
    final sink = await slowTomorrow((_) => HomeWidgets.fromDeadlines([]));
    final saved = sink.saved.single;
    expect(saved['dl'], isNull);
    final days = saved['days'] as List;
    expect(days.first['l'], hasLength(5));
    expect(days.last['part'], isFalse);
    expect(days.last['l'], isEmpty);
  });

  test('ответ на завтра сохраняет замену срока из «Сдать»', () async {
    final sink = await slowTomorrow(
      (old) =>
          HomeWidgets.fromDeadlines([Deadline(id: 2, subject: 'Новый срок', dueDate: old.dueDate, dueTime: '17:00')]),
    );
    expect(sink.saved.single['dl']['t'], 'Новый срок');
  });

  test('ответ на завтра предыдущего дня не затирает более свежие пары', () async {
    final sink = await slowTomorrow(
      (_) => HomeWidgets.fromToday(fakeApi(), '2026-10-09', TodayData(const [], null, const [], '')),
    );
    final saved = sink.saved.single;
    expect(saved['days'][0]['d'], '2026-10-09');
    expect(saved['dl'], isNull);
  });

  test('старый запрос экрана не заменяет свежие пары и не возвращает их после очистки', () async {
    final sink = HomeWidgets.sink = FakeSink();
    final older = HomeWidgets.beginToday();
    final newer = HomeWidgets.beginToday();
    final api = fakeApi();
    await HomeWidgets.fromToday(api, '2026-10-09', demoToday(), started: newer);
    await HomeWidgets.fromToday(api, '2026-10-08', demoToday(), started: older);
    expect(sink.saved.single['days'][0]['d'], '2026-10-09');
    final beforeClear = HomeWidgets.beginToday();
    await HomeWidgets.clear();
    await HomeWidgets.fromToday(api, '2026-10-10', demoToday(), started: beforeClear);
    expect(sink.ops, ['save', 'clear']);
  });

  testWidgets('«Оформление»: внизу одна строка про виджеты', (t) async {
    phone(t);
    HomeWidgets.sink = FakeSink();
    await t.pumpWidget(UiboApp(api: fakeApi(overrides: meta(true)), design2: true));
    await settle(t);
    await t.tap(find.bySemanticsLabel('Ещё'));
    await settle(t);
    await t.tap(find.text('Оформление'));
    await settle(t);
    final hint = find.textContaining('Виджеты: долгое нажатие');
    final list = find.descendant(of: find.byType(LookScreen), matching: find.byType(Scrollable)).first;
    await t.scrollUntilVisible(hint, 300, scrollable: list);
    expect(hint, findsOneWidget);
  });
}

// Баг 14.10 (скрин владельца): «идёт · кафедра 530′ до конца пары» — виджет
// считал до конца всего блока военки. Теперь блок — по паре на запись, а
// экран «Сегодня» считает до конца текущей пары.

Lesson militaryBlock() => Lesson.fromJson({
  'start': '09:00',
  'end': '15:50',
  'title': 'Военная кафедра',
  'kind': 'практика',
  'room': 'кафедра',
  'teacher': '',
  'status': 'now',
  'num': '1–4',
  'pairs': 4,
  'start_iso': '2026-10-08T09:00:00+03:00',
  'end_iso': '2026-10-08T15:50:00+03:00',
  'parts': [
    ['2026-10-08T09:00:00+03:00', '2026-10-08T10:30:00+03:00'],
    ['2026-10-08T10:40:00+03:00', '2026-10-08T12:10:00+03:00'],
    ['2026-10-08T12:40:00+03:00', '2026-10-08T14:10:00+03:00'],
    ['2026-10-08T14:20:00+03:00', '2026-10-08T15:50:00+03:00'],
  ],
});
