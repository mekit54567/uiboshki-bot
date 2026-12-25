import 'dart:convert';
import 'dart:typed_data';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:uiboshki/api/api.dart';
import 'package:uiboshki/screens/submit.dart';
import 'package:uiboshki/theme/app_theme.dart';
import 'package:uiboshki/widgets/capy.dart';

import 'fake_api.dart';
import 'util.dart';

void main() {
  test('правила задания: типы, число файлов, размер', () {
    final r = SubmitRules.fromJson({
      'accepted': ['.ZIP'],
      'labels': ['Архив ZIP'],
      'maxfiles': 5,
      'maxbytes': 10485760,
    });
    expect(r.fits('отчёт.zip'), isTrue);
    expect(r.fits('отчёт.docx'), isFalse);
    expect(r.perSubmit, 3); // за раз — не больше трёх
    expect(r.describe(), 'Архив ZIP ·\u00A0до\u00A03\u00A0файлов ·\u00A0до\u00A010\u00A0МБ');
    expect(SubmitRules.fromJson({'maxfiles': 1}).describe(), 'любые файлы ·\u00A0до\u00A01\u00A0файла');
    expect(SubmitRules.fromJson({'closed': 'срок вышел'}).closed, 'срок вышел');
  });

  testWidgets('сдать файлом: чужой тип отсекается, zip уходит, «Сдано»', (t) async {
    phone(t);
    final asked = <String>[];
    final bodies = <String, Object?>{};
    final api = fakeApi(requests: asked, bodies: bodies);
    Future<List<Picked>> pick(List<String> accepted) async {
      expect(accepted, ['.zip']); // системное окно — сразу с фильтром задания
      return [
        (name: 'отчёт.docx', bytes: Uint8List.fromList([1, 2])),
        (name: 'отчёт.zip', bytes: Uint8List.fromList([3, 4, 5])),
      ];
    }

    await t.pumpWidget(
      AppStyle(
        p: Palette.depth,
        font: FontChoice.book,
        child: MaterialApp(
          home: Scaffold(
            body: SubmitSheet(api: api, title: 'Практика 3', deadlineId: 7, pick: pick),
          ),
        ),
      ),
    );
    await settle(t);
    expect(asked, contains('GET /api/sdo/submit-rules?cmid=0&deadline_id=7'));
    expect(find.textContaining('Архив ZIP ·\u00A0до\u00A02\u00A0файлов ·\u00A0до\u00A010\u00A0МБ'), findsOneWidget);
    await t.tap(find.text('Выбрать файл'));
    await settle(t);
    expect(find.textContaining('Задание не примет: отчёт.docx'), findsOneWidget);
    expect(find.text('отчёт.zip'), findsOneWidget);
    await t.tap(find.text('Сдать'));
    await settle(t);
    final sent = bodies['POST /api/sdo/submit'] as Map;
    expect(sent['deadline_id'], 7);
    expect(sent['files'], [
      {
        'name': 'отчёт.zip',
        'data': base64Encode([3, 4, 5]),
      },
    ]);
    expect(find.text('Сдано'), findsOneWidget);
    expect(find.text('Отправлено для оценивания'), findsOneWidget);
  });

  // «Сдано» — только когда СДО подтвердил отправку (аудит 21.10, R5)
  Future<void> sendZip(WidgetTester t, Api api) async {
    Future<List<Picked>> pick(List<String> accepted) async => [
      (name: 'отчёт.zip', bytes: Uint8List.fromList([3, 4, 5])),
    ];
    await t.pumpWidget(
      AppStyle(
        p: Palette.depth,
        font: FontChoice.book,
        child: MaterialApp(
          home: Scaffold(
            body: SubmitSheet(api: api, title: 'Практика 3', deadlineId: 7, pick: pick),
          ),
        ),
      ),
    );
    await settle(t);
    await t.tap(find.text('Выбрать файл'));
    await settle(t);
    await t.tap(find.text('Сдать'));
    await settle(t);
  }

  testWidgets('черновик в СДО — не «Сдано»', (t) async {
    phone(t);
    await sendZip(
      t,
      fakeApi(
        overrides: {
          'POST /api/sdo/submit': {
            'status': 'Черновик (не отправлено)',
            'state': 'draft',
            'url': 'https://online-edu.mirea.ru/mod/assign/view.php?id=7',
          },
        },
      ),
    );
    expect(find.text('Сдано'), findsNothing);
    expect(find.text('Сохранено черновиком'), findsOneWidget);
    expect(find.textContaining('нажми там «Отправить на проверку»'), findsOneWidget);
    // UX-аудит, п. 6: дело не доделано — без прыжка, главная кнопка ведёт в задание
    expect(find.byType(CapyHop), findsNothing);
    expect(find.text('Открыть задание в СДО'), findsOneWidget);
    expect(find.text('Закрыть'), findsOneWidget);
  });

  testWidgets('непонятный ответ СДО — не «Сдано»', (t) async {
    phone(t);
    await sendZip(
      t,
      fakeApi(
        overrides: {
          'POST /api/sdo/submit': {'status': '', 'state': 'unknown'},
        },
      ),
    );
    expect(find.text('Сдано'), findsNothing);
    expect(find.text('Проверь сдачу в СДО'), findsOneWidget);
    expect(find.textContaining('не подтвердил'), findsOneWidget);
  });

  for (final (label, response) in <(String, Map<String, Object?>)>[
    ('нет поля', {'status': 'Отправлено для оценивания'}),
    ('нет значения', {'state': null}),
    ('логическое значение', {'state': true}),
    ('незнакомый статус', {'state': 'processing'}),
  ]) {
    testWidgets('СДО без подтверждения ($label) не показывает успех', (t) async {
      phone(t);
      final requests = <String>[];
      await sendZip(t, fakeApi(requests: requests, overrides: {'POST /api/sdo/submit': response}));
      expect(find.text('Проверь сдачу в СДО'), findsOneWidget);
      expect(find.text('Сдано'), findsNothing);
      expect(find.text('Отлично'), findsNothing);
      expect(find.byType(CapyHop), findsNothing);
      expect(requests.where((r) => r == 'POST /api/sdo/submit'), hasLength(1));
    });
  }

  testWidgets('связь оборвалась во время сдачи — не «файл не ушёл»', (t) async {
    phone(t);
    var off = false;
    final api = fakeApi(offline: () => off);
    Future<List<Picked>> pick(List<String> accepted) async => [
      (name: 'отчёт.zip', bytes: Uint8List.fromList([3, 4, 5])),
    ];
    await t.pumpWidget(
      AppStyle(
        p: Palette.depth,
        font: FontChoice.book,
        child: MaterialApp(
          home: Scaffold(
            body: SubmitSheet(api: api, title: 'Практика 3', deadlineId: 7, pick: pick),
          ),
        ),
      ),
    );
    await settle(t);
    await t.tap(find.text('Выбрать файл'));
    await settle(t);
    off = true;
    await t.tap(find.text('Сдать'));
    await settle(t);
    expect(find.text('Сдано'), findsNothing);
    expect(find.textContaining('не ушёл'), findsNothing);
    expect(find.textContaining('не знаем, дошёл ли файл'), findsOneWidget);
  });
}
