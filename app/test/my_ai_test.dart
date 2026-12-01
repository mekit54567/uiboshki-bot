import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:uiboshki/screens/my_ai.dart';

import 'fake_api.dart';
import 'util.dart';

void main() {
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
    await t.pumpWidget(MaterialApp(home: MyAiScreen(api: api)));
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
