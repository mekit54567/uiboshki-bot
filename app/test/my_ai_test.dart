import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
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
    expect(t.widget<Text>(find.text(FitWords.glue('Подключение AI-агента'))).style?.fontFamily, 'SourceSerif');
    expect(find.textContaining('Not Found'), findsNothing);
    expect(find.text('Не удалось загрузить подключения'), findsOneWidget);
    await t.tap(find.text('Повторить'));
    await settle(t);
    expect(find.text('Аккаунт: student'), findsOneWidget);
    expect(calls, 2);
  });

  testWidgets('в списке только ChatGPT и Claude; Claude без действий подключения', (t) async {
    phone(t);
    const names = {'qwen': 'Qwen', 'claude': 'Claude', 'kimi': 'Kimi', 'chatgpt': 'ChatGPT', 'gemini': 'Gemini'};
    final api = fakeApi(
      overrides: {
        'GET /api/my-ai': {
          'account': 'Студент',
          'eligible': true,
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
    final chatgpt = find.text('ChatGPT');
    final claude = find.text('Claude');
    final intro = find.text('Подключи свой ИИ, чтобы спрашивать про расписание, дедлайны и баллы.');
    final hint = find.textContaining('При подключении уже отмечено чтение этих данных.');
    expect(intro, findsOneWidget);
    expect(hint, findsOneWidget);
    expect(t.widget<Text>(intro).style?.fontSize, 16);
    expect(t.widget<Text>(hint).style?.fontSize, 14);
    expect(t.getBottomLeft(intro).dy, lessThan(t.getTopLeft(hint).dy));
    expect(find.textContaining('Файлы разрешаешь отдельно.'), findsOneWidget);
    expect(find.textContaining('Сдачу работ можно разрешить, если её включили для сервиса.'), findsOneWidget);
    expect(t.getTopLeft(chatgpt).dy, lessThan(t.getTopLeft(claude).dy));
    expect(find.text('Тестируем доступ к другим моделям'), findsNothing);
    expect(find.text('Проверяем подключение'), findsOneWidget);
    expect(find.ancestor(of: claude, matching: find.byType(ExpansionTile)), findsNothing);
    expect(find.text('Выданный доступ'), findsNothing);
    for (final name in ['Gemini', 'Qwen', 'Kimi']) {
      expect(find.text(name), findsNothing);
    }
    expect(find.text('Скопировать адрес MCP'), findsNothing);
    expect(find.text('Подключить'), findsNothing);
  });

  testWidgets('при закрытом доступе ChatGPT показывает причину без действий подключения', (t) async {
    phone(t);
    final api = fakeApi(
      overrides: {
        'GET /api/my-ai': {
          'account': 'Студент',
          'eligible': false,
          'mcp_url': 'https://example.test/mcp',
          'clients': [
            {'id': 'chatgpt', 'name': 'ChatGPT', 'manual': true, 'url': 'https://example.test/connect'},
          ],
          'connections': [],
          'history': [],
        },
      },
    );
    await t.pumpWidget(screen(api));
    await settle(t);
    expect(find.text('Для этого аккаунта подключение пока недоступно.'), findsOneWidget);
    expect(find.text('Доступ пока закрыт'), findsNWidgets(2));
    expect(find.byType(ExpansionTile), findsNothing);
    expect(find.text('Скопировать адрес MCP'), findsNothing);
    expect(find.text('Открыть плагины ChatGPT'), findsNothing);
    expect(find.text('Подключить'), findsNothing);
  });

  testWidgets('срок общего доступа показывается по московскому времени', (t) async {
    phone(t);
    final nextYear = DateTime.now().year + 1;
    final deadline = DateTime.utc(nextYear, 1, 31, 21);
    final api = fakeApi(
      overrides: {
        'GET /api/my-ai': {
          'account': 'Студент',
          'eligible': true,
          'promo_end': deadline.millisecondsSinceEpoch ~/ 1000,
          'clients': [],
          'connections': [],
          'history': [],
        },
      },
    );
    await t.pumpWidget(screen(api));
    await settle(t);
    expect(find.text('Общий доступ до 1 февраля $nextYear г. в 00:00 МСК.'), findsOneWidget);
  });

  testWidgets('гранты Claude и клиента без метаданных доступны для управления', (t) async {
    phone(t);
    final api = fakeApi(
      overrides: {
        'GET /api/my-ai': {
          'account': 'Студент',
          'eligible': true,
          'mcp_url': 'https://example.test/mcp',
          'clients': [
            {'id': 'claude', 'name': 'Claude', 'manual_ready': true, 'url': 'https://example.test/connect'},
          ],
          'connections': [
            {'client': 'claude', 'scopes': 'study.read'},
            {'client': 'legacy-client', 'scopes': 'files.read'},
          ],
          'history': [],
        },
      },
    );
    await t.pumpWidget(screen(api));
    await settle(t);

    final claude = find.text('Claude');
    final legacy = find.text('legacy-client');
    final section = find.text('Выданный доступ');
    expect(t.getTopLeft(claude).dy, lessThan(t.getTopLeft(section).dy));
    expect(t.getTopLeft(section).dy, lessThan(t.getTopLeft(legacy).dy));

    await t.tap(claude.hitTestable());
    await settle(t);
    expect(find.text('Учебные данные'), findsOneWidget);
    expect(find.text('Отозвать подключение'), findsOneWidget);
    expect(find.text('Подключить'), findsNothing);
    expect(find.text('Открыть ИИ'), findsNothing);
    expect(find.text('Скопировать адрес'), findsNothing);
    await t.tap(claude.hitTestable());
    await settle(t);

    await t.ensureVisible(legacy);
    await t.pumpAndSettle();
    await t.tap(legacy.hitTestable());
    await settle(t);
    expect(find.text('Файлы и лекции'), findsOneWidget);
    expect(find.text('Отозвать подключение'), findsOneWidget);
  });

  testWidgets('сохранённое подключение доступно для управления при закрытом доступе', (t) async {
    phone(t);
    final api = fakeApi(
      overrides: {
        'GET /api/my-ai': {
          'account': 'Студент',
          'eligible': false,
          'mcp_url': 'https://example.test/mcp',
          'clients': [
            {'id': 'chatgpt', 'name': 'ChatGPT', 'manual': true, 'url': 'https://example.test/connect'},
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
    expect(find.text('Отключить: Сдача работ').hitTestable(), findsOneWidget);
    expect(find.text('Отозвать подключение').hitTestable(), findsOneWidget);
    expect(find.byType(FilledButton), findsNothing);
    expect(find.text('Как подключить ещё раз'), findsNothing);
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
              {'id': 'claude', 'name': 'Claude', 'manual_ready': false},
            ],
            'connections': [],
            'history': [],
          },
        },
      );
      await t.pumpWidget(screen(api, palette: palette));
      await settle(t);
      final title = find.text(FitWords.glue('Подключение AI-агента'));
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
      final primary = find.widgetWithText(FilledButton, 'Открыть плагины ChatGPT');
      expect(find.byType(FilledButton), findsOneWidget);
      await t.ensureVisible(primary);
      await t.pumpAndSettle();
      expect(primary.hitTestable(), findsOneWidget);
      expect(t.getSize(primary).height, greaterThanOrEqualTo(48));
      expect(t.getTopRight(primary).dx, lessThanOrEqualTo(320));
      expect(find.text('URL-адрес сервера MCP'), findsOneWidget);
      expect(find.textContaining('в поле «URL-адрес сервера»'), findsOneWidget);
      final browserFallback = find.text('Если открылось приложение');
      final browserCopy = find.widgetWithText(TextButton, 'Скопировать ссылку для браузера');
      expect(browserCopy, findsNothing);
      for (final action in ['Скопировать адрес MCP', 'Справка OpenAI']) {
        final button = find.widgetWithText(TextButton, action);
        await t.ensureVisible(button);
        await t.pumpAndSettle();
        expect(button.hitTestable(), findsOneWidget);
      }
      await t.ensureVisible(browserFallback);
      await settle(t);
      await t.tap(browserFallback.hitTestable());
      await settle(t);
      await t.ensureVisible(browserCopy);
      await settle(t);
      expect(browserCopy.hitTestable(), findsOneWidget);
      expect(t.getTopRight(browserCopy).dx, lessThanOrEqualTo(320));

      final claude = find.text('Claude');
      await t.scrollUntilVisible(claude, 180, scrollable: find.byType(Scrollable).first);
      await t.pumpAndSettle();
      final status = find.text('Проверяем подключение');
      expect(status, findsOneWidget);
      expect(t.getTopLeft(status).dx, greaterThanOrEqualTo(0));
      expect(t.getTopRight(status).dx, lessThanOrEqualTo(320));
      expect(t.widget<Text>(status).style?.color, palette.muted);
      expect(find.text('Подключить'), findsNothing);
      expect(t.takeException(), isNull);
    });
  }

  for (final palette in [Palette.paper, Palette.night]) {
    testWidgets('ручное подключение Claude при 320 и 200%, тёмная: ${palette.dark}', (t) async {
      const settingsUrl = 'https://claude.ai/customize/connectors#no_universal_links';
      const mcpUrl = 'https://example.test/mcp';
      await loadFonts();
      t.view.devicePixelRatio = 1;
      t.view.physicalSize = const Size(320, 568);
      t.platformDispatcher.textScaleFactorTestValue = 2;
      addTearDown(t.view.reset);
      addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
      const launcher = MethodChannel('plugins.flutter.io/url_launcher');
      final messenger = t.binding.defaultBinaryMessenger;
      final launches = <MethodCall>[];
      final copied = <String>[];
      messenger.setMockMethodCallHandler(launcher, (call) async {
        launches.add(call);
        return true;
      });
      messenger.setMockMethodCallHandler(SystemChannels.platform, (call) async {
        if (call.method == 'Clipboard.setData') copied.add((call.arguments as Map)['text'] as String);
        return null;
      });
      addTearDown(() => messenger.setMockMethodCallHandler(launcher, null));
      addTearDown(() => messenger.setMockMethodCallHandler(SystemChannels.platform, null));
      final api = fakeApi(
        overrides: {
          'GET /api/my-ai': {
            'account': 'Тестовый студент',
            'eligible': true,
            'mcp_url': mcpUrl,
            'clients': [
              {'id': 'claude', 'name': 'Claude', 'manual_ready': true, 'url': 'https://example.test/connect'},
            ],
            'connections': [],
            'history': [],
          },
        },
      );
      await t.pumpWidget(screen(api, palette: palette));
      await settle(t);
      final claude = find.text('Claude');
      await t.scrollUntilVisible(claude, 180, scrollable: find.byType(Scrollable).first);
      await settle(t);
      await t.tap(claude.hitTestable());
      await settle(t);
      expect(find.byType(FilledButton), findsOneWidget);
      expect(find.textContaining('Automatic registration (DCR)'), findsOneWidget);
      expect(find.textContaining('Use your own OAuth client'), findsOneWidget);
      for (final (type, label) in [
        (FilledButton, 'Открыть настройки Claude'),
        (TextButton, 'Скопировать ссылку'),
        (TextButton, 'Скопировать адрес'),
        (TextButton, 'Скопировать Client ID'),
      ]) {
        final button = find.widgetWithText(type, label);
        await t.ensureVisible(button);
        await settle(t);
        expect(button.hitTestable(), findsOneWidget);
        expect(t.getSize(button).height, greaterThanOrEqualTo(48));
        expect(t.getTopRight(button).dx, lessThanOrEqualTo(320));
        await t.tap(button.hitTestable());
        await settle(t);
      }
      expect(launches, hasLength(1));
      expect(launches.single.method, 'launch');
      expect(launches.single.arguments, containsPair('url', settingsUrl));
      expect(launches.single.arguments, containsPair('useSafariVC', false));
      expect(copied, [settingsUrl, mcpUrl, 'claude']);
      expect(find.byWidgetPredicate((widget) => widget is SelectableText && widget.data == settingsUrl), findsOneWidget);
      expect(find.byWidgetPredicate((widget) => widget is SelectableText && widget.data == 'claude'), findsOneWidget);
      expect(
        find.byWidgetPredicate((widget) => widget is SelectableText && widget.data == 'https://example.test/mcp'),
        findsOneWidget,
      );
      expect(find.text('Подключить'), findsNothing);
      expect(find.text('Открыть ИИ'), findsNothing);
      expect(t.takeException(), isNull);
    });
  }

  testWidgets('отказ буфера обмена оставляет Client ID доступным для ручного копирования', (t) async {
    phone(t);
    final clipboardWrites = <String>[];
    final messenger = t.binding.defaultBinaryMessenger;
    messenger.setMockMethodCallHandler(SystemChannels.platform, (call) async {
      if (call.method == 'Clipboard.setData') {
        clipboardWrites.add((call.arguments as Map)['text'] as String);
        throw PlatformException(code: 'permission-denied');
      }
      return null;
    });
    addTearDown(() => messenger.setMockMethodCallHandler(SystemChannels.platform, null));

    final api = fakeApi(
      overrides: {
        'GET /api/my-ai': {
          'account': 'Студент',
          'eligible': true,
          'mcp_url': 'https://example.test/mcp',
          'clients': [
            {'id': 'claude', 'name': 'Claude', 'manual_ready': true},
          ],
          'connections': [],
          'history': [],
        },
      },
    );
    await t.pumpWidget(screen(api));
    await settle(t);
    await t.tap(find.text('Claude').hitTestable());
    await settle(t);

    final copy = find.widgetWithText(TextButton, 'Скопировать Client ID');
    await t.ensureVisible(copy);
    await settle(t);
    await t.tap(copy.hitTestable());
    await settle(t);

    expect(clipboardWrites, ['claude']);
    final message = find.text('Не удалось скопировать. Выдели значение и скопируй вручную.');
    expect(message, findsOneWidget);
    expect(
      find.ancestor(
        of: message,
        matching: find.byWidgetPredicate((widget) => widget is Semantics && widget.properties.liveRegion == true),
      ),
      findsOneWidget,
    );
    expect(find.text('Client ID скопирован'), findsNothing);
    expect(find.byWidgetPredicate((widget) => widget is SelectableText && widget.data == 'claude'), findsOneWidget);
    expect(t.takeException(), isNull);
  });

  testWidgets('повторное подключение ChatGPT открывает веб-версию и копирует отдельные адреса', (t) async {
    phone(t);
    const pluginsUrl = 'https://chatgpt.com/plugins?no_universal_links=1';
    const mcpUrl = 'https://example.test/mcp';
    final messenger = t.binding.defaultBinaryMessenger;
    const launcher = MethodChannel('plugins.flutter.io/url_launcher');
    final launches = <MethodCall>[];
    final copied = <String>[];
    messenger.setMockMethodCallHandler(launcher, (call) async {
      launches.add(call);
      return true;
    });
    messenger.setMockMethodCallHandler(SystemChannels.platform, (call) async {
      if (call.method == 'Clipboard.setData') copied.add((call.arguments as Map)['text'] as String);
      return null;
    });
    addTearDown(() => messenger.setMockMethodCallHandler(launcher, null));
    addTearDown(() => messenger.setMockMethodCallHandler(SystemChannels.platform, null));
    final api = fakeApi(
      overrides: {
        'GET /api/my-ai': {
          'account': 'Студент',
          'eligible': true,
          'mcp_url': mcpUrl,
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
    final warning = find.textContaining('Повторное подключение заменит предыдущий доступ');
    final setup = find.widgetWithText(FilledButton, 'Открыть плагины ChatGPT');
    expect(reconnect.hitTestable(), findsOneWidget);
    expect(setup, findsNothing);
    expect(warning, findsNothing);
    expect(find.text('Справка OpenAI'), findsNothing);

    await t.tap(reconnect.hitTestable());
    await settle(t);
    expect(setup, findsOneWidget);
    expect(warning, findsOneWidget);
    final copyAddress = find.widgetWithText(TextButton, 'Скопировать адрес MCP');
    final browserFallback = find.text('Если открылось приложение');
    final copyBrowser = find.widgetWithText(TextButton, 'Скопировать ссылку для браузера');
    final browserUrl = find.byWidgetPredicate((widget) => widget is SelectableText && widget.data == pluginsUrl);
    expect(copyAddress, findsOneWidget);
    expect(copyBrowser, findsNothing);
    expect(browserUrl, findsNothing);
    expect(find.text('Справка OpenAI'), findsOneWidget);
    expect(find.text('Отозвать подключение').hitTestable(), findsOneWidget);

    await t.ensureVisible(setup);
    await settle(t);
    await t.tap(setup.hitTestable());
    await settle(t);
    expect(launches, hasLength(1));
    expect(launches.single.method, 'launch');
    expect(launches.single.arguments, containsPair('url', pluginsUrl));
    expect(launches.single.arguments, containsPair('useSafariVC', false));

    await t.ensureVisible(copyAddress);
    await settle(t);
    await t.tap(copyAddress.hitTestable());
    await settle(t);
    expect(copied, [mcpUrl]);

    await t.ensureVisible(browserFallback);
    await settle(t);
    await t.tap(browserFallback.hitTestable());
    await settle(t);
    expect(browserUrl, findsOneWidget);
    await t.ensureVisible(copyBrowser);
    await settle(t);
    await t.tap(copyBrowser.hitTestable());
    await settle(t);
    expect(copied, [mcpUrl, pluginsUrl]);
    await t.ensureVisible(reconnect);
    await settle(t);
    await t.tap(reconnect.hitTestable());
    await settle(t);
    expect(setup, findsNothing);
    final revoke = find.text('Отозвать подключение');
    await t.ensureVisible(revoke);
    await settle(t);
    expect(revoke.hitTestable(), findsOneWidget);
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
                  {
                    'id': 'qwen',
                    'name': 'Qwen',
                    'details': 'Qwen Code',
                    'manual': true,
                    'url': 'https://example.test/connect',
                  },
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
    final qwen = find.text('Qwen');
    final granted = find.text('Выданный доступ');
    await t.scrollUntilVisible(qwen, 200, scrollable: find.byType(Scrollable).first);
    await t.pumpAndSettle();
    expect(t.getTopLeft(granted).dy, lessThan(t.getTopLeft(qwen).dy));
    await t.tap(qwen.hitTestable());
    await t.pumpAndSettle();
    final read = find.text('Учебные данные');
    final removeSubmit = find.widgetWithText(TextButton, 'Отключить: Сдача работ');
    final revoke = find.widgetWithText(TextButton, 'Отозвать подключение');
    expect(find.text('Подключено'), findsOneWidget);
    expect(read, findsOneWidget);
    expect(find.text('https://example.test/mcp'), findsNothing);
    expect(find.text('Скопировать адрес'), findsNothing);
    expect(find.text('Подключить'), findsNothing);
    expect(find.text('Открыть ИИ'), findsNothing);

    await t.ensureVisible(removeSubmit);
    await t.pumpAndSettle();
    await t.tap(removeSubmit.hitTestable());
    await settle(t);
    expect(find.text('Подключено'), findsOneWidget);
    expect(removeSubmit, findsNothing);
    expect(read, findsOneWidget);

    await t.ensureVisible(revoke);
    await t.pumpAndSettle();
    await t.tap(revoke.hitTestable());
    await settle(t);
    expect(find.text('Подключено'), findsNothing);
    expect(qwen, findsNothing);
    expect(granted, findsNothing);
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
