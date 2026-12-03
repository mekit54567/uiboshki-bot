import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:uiboshki/api/api.dart';
import 'package:uiboshki/screens/my_ai.dart';
import 'package:uiboshki/theme/app_theme.dart';
import 'package:uiboshki/widgets/common.dart';

import 'fake_api.dart';
import 'util.dart';

Widget screen(Api api, {Palette palette = Palette.depth}) => AppStyle(
  p: palette,
  font: FontChoice.book,
  child: MaterialApp(home: MyAiScreen(api: api)),
);

void main() {
  testWidgets('заголовок из брендбука остаётся при 404, повтор загружает подключения', (t) async {
    phone(t);
    var calls = 0;
    final api = Api(
      client: MockClient((req) async {
        expect(req.url.path, '/api/v1/my-ai');
        expect(req.headers['Authorization'], 'Bearer device');
        calls++;
        if (calls == 1) return http.Response('{"detail":"Not Found"}', 404);
        return http.Response('{"account":"student","eligible":true,"clients":[],"connections":[],"history":[]}', 200);
      }),
    )..token = 'device';
    await t.pumpWidget(screen(api));
    await settle(t);
    expect(t.widget<Text>(find.text(FitWords.glue('ИИ-помощники'))).style?.fontFamily, 'SourceSerif');
    expect(find.textContaining('Not Found'), findsNothing);
    expect(find.text('Не удалось загрузить подключения'), findsOneWidget);
    await t.tap(find.text('Повторить'));
    await settle(t);
    expect(find.text('Аккаунт: student'), findsOneWidget);
    expect(calls, 2);
  });

  testWidgets('любого провайдера можно открыть при закрытом доступе', (t) async {
    phone(t);
    const names = {'chatgpt': 'ChatGPT', 'claude': 'Claude', 'gemini': 'Gemini', 'qwen': 'Qwen', 'kimi': 'Kimi'};
    final api = fakeApi(
      overrides: {
        'GET /api/my-ai': {
          'account': 'Студент',
          'eligible': false,
          'mcp_url': 'https://example.test/mcp',
          'clients': [
            for (final entry in names.entries)
              {'id': entry.key, 'name': entry.value, 'manual': true, 'url': 'https://example.test/connect'},
          ],
          'connections': [],
          'history': [],
        },
      },
    );
    await t.pumpWidget(screen(api));
    await settle(t);
    const unavailable = 'Подключение ещё не открыто для этого аккаунта.';
    expect(find.text(unavailable), findsNothing);
    for (final name in names.values) {
      final card = find.text(name);
      await t.ensureVisible(card);
      await t.tap(card);
      await t.pumpAndSettle();
      expect(find.text(unavailable), findsOneWidget);
      expect(find.text('Скопировать адрес'), findsNothing);
      expect(find.text('Открыть плагины ChatGPT'), findsNothing);
      expect(find.text('Подключить'), findsNothing);
      await t.tap(card);
      await t.pumpAndSettle();
    }
  });

  for (final palette in [Palette.paper, Palette.night]) {
    testWidgets('узкий экран и крупный текст: шаги ChatGPT, тема ${palette.dark}', (t) async {
      await loadFonts();
      t.view.devicePixelRatio = 1;
      t.view.physicalSize = const Size(320, 568);
      t.platformDispatcher.textScaleFactorTestValue = 2;
      addTearDown(t.view.reset);
      addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
      final api = fakeApi(
        overrides: {
          'GET /api/my-ai': {
            'account': 'Тестовый аккаунт с длинным именем',
            'eligible': true,
            'mcp_url': 'https://example.test/mcp',
            'clients': [
              {'id': 'chatgpt', 'name': 'ChatGPT', 'manual': true},
              {'id': 'claude', 'name': 'Claude', 'manual': false},
            ],
            'connections': [],
            'history': [],
          },
        },
      );
      await t.pumpWidget(screen(api, palette: palette));
      await settle(t);
      final title = find.text(FitWords.glue('ИИ-помощники'));
      expect(title, findsOneWidget);
      expect(t.getTopLeft(title).dx, greaterThanOrEqualTo(0));
      expect(t.getTopRight(title).dx, lessThanOrEqualTo(320));

      final chatgpt = find.text('ChatGPT');
      await t.scrollUntilVisible(chatgpt, 180);
      await t.pumpAndSettle();
      await t.tap(chatgpt);
      await settle(t);
      for (var step = 1; step <= 3; step++) {
        final instruction = find.textContaining(RegExp('^$step[.] '));
        expect(instruction, findsOneWidget);
        expect(t.getTopLeft(instruction).dx, greaterThanOrEqualTo(0));
        expect(t.getTopRight(instruction).dx, lessThanOrEqualTo(320));
      }
      for (final action in ['Открыть плагины ChatGPT', 'Скопировать адрес', 'Справка OpenAI']) {
        final button = find.widgetWithText(TextButton, action);
        await t.ensureVisible(button);
        await t.pumpAndSettle();
        expect(button.hitTestable(), findsOneWidget);
      }

      final claude = find.text('Claude');
      await t.scrollUntilVisible(claude, 180, scrollable: find.byType(Scrollable).first);
      await t.pumpAndSettle();
      await t.tap(claude);
      await settle(t);
      expect(find.text('Подключение готовится'), findsOneWidget);
      expect(find.text('Подключить'), findsNothing);
      expect(t.takeException(), isNull);
    });
  }

  testWidgets('повторное подключение ChatGPT свёрнуто под разрешениями', (t) async {
    phone(t);
    final api = fakeApi(
      overrides: {
        'GET /api/my-ai': {
          'account': 'Студент',
          'eligible': true,
          'mcp_url': 'https://example.test/mcp',
          'clients': [
            {'id': 'chatgpt', 'name': 'ChatGPT', 'manual': true},
          ],
          'connections': [
            {'client': 'chatgpt', 'scopes': 'study.read submit.write'},
          ],
          'history': [],
        },
      },
    );
    await t.pumpWidget(screen(api));
    await settle(t);
    await t.tap(find.text('ChatGPT').hitTestable());
    await settle(t);

    expect(find.text('Подключено'), findsOneWidget);
    expect(find.text('Учебные данные'), findsOneWidget);
    expect(find.text('Отключить: Сдача работ').hitTestable(), findsOneWidget);
    expect(find.text('Отозвать подключение').hitTestable(), findsOneWidget);
    final reconnect = find.text('Как подключить ещё раз');
    final setup = find.text('Открыть плагины ChatGPT');
    expect(reconnect.hitTestable(), findsOneWidget);
    expect(setup, findsNothing);
    expect(find.text('Справка OpenAI'), findsNothing);

    await t.tap(reconnect.hitTestable());
    await settle(t);
    expect(setup, findsOneWidget);
    expect(find.text('Скопировать адрес'), findsOneWidget);
    expect(find.text('Справка OpenAI'), findsOneWidget);
    expect(find.text('Отозвать подключение').hitTestable(), findsOneWidget);

    await t.tap(reconnect.hitTestable());
    await settle(t);
    expect(setup, findsNothing);
    expect(find.text('Отозвать подключение').hitTestable(), findsOneWidget);
  });

  testWidgets('частичный отзыв сохраняет чтение, полный снимает подключение', (t) async {
    phone(t);
    final requests = <String>[];
    String? scopes = 'study.read submit.write';
    final api = Api(
      client: MockClient((req) async {
        final query = req.url.hasQuery ? '?${req.url.query}' : '';
        final request = '${req.method} ${req.url.path}$query';
        requests.add(request);
        switch (request) {
          case 'GET /api/v1/my-ai':
            return http.Response.bytes(
              utf8.encode(jsonEncode({
                'account': 'Студент',
                'eligible': true,
                'mcp_url': 'https://example.test/mcp',
                'clients': [
                  {'id': 'qwen', 'name': 'Qwen', 'details': 'Qwen Code', 'manual': true},
                ],
                'connections': [
                  if (scopes != null) {'client': 'qwen', 'scopes': scopes},
                ],
                'history': [],
              })),
              200,
              headers: {'content-type': 'application/json'},
            );
          case 'DELETE /api/v1/my-ai/qwen?remove_scope=submit.write':
            scopes = 'study.read';
            return http.Response('{"ok":true}', 200);
          case 'DELETE /api/v1/my-ai/qwen':
            scopes = null;
            return http.Response('{"ok":true}', 200);
          default:
            throw StateError('Неожиданный запрос: $request');
        }
      }),
    )..token = 'test-device';

    await t.pumpWidget(screen(api));
    await settle(t);
    await t.tap(find.text('Qwen').hitTestable());
    await t.pumpAndSettle();
    final read = find.text('Учебные данные');
    final removeSubmit = find.widgetWithText(TextButton, 'Отключить: Сдача работ');
    final revoke = find.widgetWithText(TextButton, 'Отозвать подключение');
    expect(find.text('Подключено'), findsOneWidget);
    expect(read, findsOneWidget);
    expect(find.text('https://example.test/mcp'), findsOneWidget);
    expect(find.text('Скопировать адрес'), findsOneWidget);

    await t.tap(removeSubmit.hitTestable());
    await settle(t);
    expect(find.text('Подключено'), findsOneWidget);
    expect(removeSubmit, findsNothing);
    expect(read, findsOneWidget);

    await t.tap(revoke.hitTestable());
    await settle(t);
    expect(find.text('Подключено'), findsNothing);
    expect(find.text('Можно подключить'), findsOneWidget);
    expect(read, findsNothing);
    expect(removeSubmit, findsNothing);
    expect(revoke, findsNothing);
    expect(requests, [
      'GET /api/v1/my-ai',
      'DELETE /api/v1/my-ai/qwen?remove_scope=submit.write',
      'GET /api/v1/my-ai',
      'DELETE /api/v1/my-ai/qwen',
      'GET /api/v1/my-ai',
    ]);
    expect(t.takeException(), isNull);
  });
}
