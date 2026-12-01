import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:uiboshki/api/api.dart';
import 'package:uiboshki/theme/app_theme.dart';
import 'package:uiboshki/screens/my_ai.dart';

import 'fake_api.dart';
import 'util.dart';

Widget screen(Api api) => AppStyle(
  p: Palette.depth,
  font: FontChoice.book,
  child: MaterialApp(home: MyAiScreen(api: api)),
);

void main() {
  testWidgets('заголовок из брендбука остаётся при 404, повтор загружает подключения', (t) async {
    phone(t);
    var calls = 0;
    final api = Api(client: MockClient((req) async {
      expect(req.url.path, '/api/v1/my-ai');
      expect(req.headers['Authorization'], 'Bearer device');
      calls++;
      if (calls == 1) return http.Response('{"detail":"Not Found"}', 404);
      return http.Response('{"account":"student","eligible":true,"clients":[],"connections":[],"history":[]}', 200);
    }))..token = 'device';
    await t.pumpWidget(screen(api));
    await settle(t);
    expect(t.widget<Text>(find.text('Мой ИИ')).style?.fontFamily, 'SourceSerif');
    expect(find.textContaining('Not Found'), findsNothing);
    expect(find.text('Не удалось загрузить подключения'), findsOneWidget);
    await t.tap(find.text('Повторить'));
    await settle(t);
    expect(find.text('Аккаунт: student'), findsOneWidget);
    expect(calls, 2);
  });

  testWidgets('доступ к сдаче можно убрать отдельно от чтения', (t) async {
    phone(t);
    final requests = <String>[];
    final api = fakeApi(requests: requests, overrides: {
      'GET /api/my-ai': {
        'account': 'Студент',
        'eligible': true,
        'clients': [
          {'id': 'qwen', 'name': 'Qwen', 'details': 'Qwen Code'},
        ],
        'connections': [
          {'client': 'qwen', 'scopes': 'study.read submit.write'},
        ],
        'history': [],
      },
    });
    await t.pumpWidget(screen(api));
    await settle(t);
    expect(find.text('Учебные данные'), findsOneWidget);
    await t.tap(find.text('Отключить: Сдача работ'));
    await settle(t);
    expect(requests, contains('DELETE /api/my-ai/qwen?remove_scope=submit.write'));
    expect(requests.where((request) => request == 'GET /api/my-ai'), hasLength(2));
    expect(t.takeException(), isNull);
    expect(find.text('Отозвать подключение'), findsOneWidget);
  });
}
