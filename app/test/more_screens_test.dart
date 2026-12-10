import 'package:flutter/material.dart';
import 'package:flutter/rendering.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:uiboshki/main.dart';
import 'package:uiboshki/screens/notify.dart';
import 'package:uiboshki/screens/security.dart';
import 'package:uiboshki/theme/app_theme.dart';
import 'package:uiboshki/theme/look.dart';
import 'package:uiboshki/widgets/common.dart';

import 'fake_api.dart';
import 'util.dart';

Widget _wrap(Widget child) => AppStyle(
  p: Palette.depth,
  font: FontChoice.book,
  child: MaterialApp(home: child),
);

const _sessions = {
  'items': [
    {'id': 11, 'device': 'Капибара · Android', 'last_seen': '2026-10-08 07:00:00', 'current': true},
    {'id': 12, 'device': 'Chrome · Windows', 'last_seen': '2026-10-01 12:00:00', 'current': false},
  ],
};

const _identities = {
  'items': [],
  'available': [
    {'id': 'vk', 'name': 'VK ID'},
    {'id': 'yandex', 'name': 'Яндекс ID'},
  ],
  'telegram': true,
};

void main() {
  setUp(() => SharedPreferences.setMockInitialValues({}));

  testWidgets('уведомления: выключатель и день недели уходят на сервер', (t) async {
    phone(t);
    final asked = <String>[];
    final bodies = <String, Object?>{};
    final api = fakeApi(requests: asked, bodies: bodies);
    await t.pumpWidget(_wrap(NotifyScreen(api: api)));
    await settle(t);
    expect(asked, contains('GET /api/notify'));
    expect(find.text('Утреннее расписание'), findsOneWidget);
    expect(find.textContaining('в браузере; в приложении — скоро'), findsOneWidget);

    await t.tap(find.byKey(const Key('notify:weather')));
    await settle(t);
    expect(bodies['POST /api/notify'], {
      'prefs': {'weather': false},
    });

    await t.tap(find.byKey(const Key('days:morning_days:6')));
    await settle(t);
    expect(bodies['POST /api/notify'], {
      'prefs': {
        'morning_days': [0, 1, 2, 3, 4, 5],
      },
    });

    // сценарий перед первой парой — пресет «30 мин»
    await t.drag(find.byType(ListView), const Offset(0, -300));
    await settle(t);
    await t.tap(find.byKey(const Key('remind:remind_first:30 мин')));
    await settle(t);
    expect(bodies['POST /api/notify'], {
      'prefs': {'remind_first': 30},
    });

    // общий выключатель — карточки прячутся
    await t.ensureVisible(find.byKey(const Key('notify:subscribed')));
    await settle(t);
    await t.tap(find.byKey(const Key('notify:subscribed')));
    await settle(t);
    expect(bodies['POST /api/notify'], {'subscribed': false});
    expect(find.text('Утреннее расписание'), findsNothing);
  });

  testWidgets('безопасность: устройства, выйти на чужом и везде', (t) async {
    phone(t);
    final asked = <String>[];
    var loggedOut = 0;
    final api = fakeApi(requests: asked, overrides: {'GET /api/auth/sessions': _sessions});
    await t.pumpWidget(_wrap(SecurityScreen(api: api, onLogout: () => loggedOut++)));
    await settle(t);
    expect(find.text('Капибара · Android · это'), findsOneWidget);
    expect(find.text('Chrome · Windows'), findsOneWidget);
    expect(find.text('Как защищены данные'), findsOneWidget);

    await t.tap(find.text('Выйти').at(1)); // чужое устройство — остаёмся
    await settle(t);
    expect(asked, contains('DELETE /api/auth/sessions/12'));
    expect(loggedOut, 0);

    await t.tap(find.text('Выйти везде'));
    await settle(t);
    await t.tap(find.text('Выйти везде').last); // подтверждение
    await settle(t);
    expect(asked, contains('POST /api/auth/logout?everywhere=true'));
    expect(loggedOut, 1);
  });

  testWidgets('безопасность: привязать VK — ссылка в браузер, отвязать', (t) async {
    phone(t);
    final asked = <String>[];
    final bodies = <String, Object?>{};
    Uri? opened;
    final api = fakeApi(
      requests: asked,
      bodies: bodies,
      overrides: {
        'GET /api/auth/sessions': _sessions,
        'GET /api/auth/identities': _identities,
        'POST /api/auth/vk/link': {'url': 'https://id.vk.com/authorize?state=l1'},
      },
    );
    await t.pumpWidget(_wrap(SecurityScreen(api: api, onLogout: () {}, open: (u) async => opened = u)));
    await settle(t);
    expect(find.text('Вход без Telegram'), findsOneWidget);
    await t.tap(find.text('Привязать').first);
    await settle(t);
    expect(bodies['POST /api/auth/vk/link'], {'client': 'app'});
    expect(opened.toString(), 'https://id.vk.com/authorize?state=l1');

    // привязанный — кнопка «Отвязать»
    final linked = fakeApi(
      requests: asked,
      overrides: {
        'GET /api/auth/sessions': _sessions,
        'GET /api/auth/identities': {
          ..._identities,
          'items': [
            {'provider': 'yandex', 'name': 'Аня', 'title': 'Яндекс ID'},
          ],
        },
      },
    );
    await t.pumpWidget(_wrap(SecurityScreen(key: const Key('2'), api: linked, onLogout: () {})));
    await settle(t);
    await t.tap(find.text('Отвязать'));
    await settle(t);
    expect(asked, contains('DELETE /api/auth/identities/yandex'));
  });

  for (final fresh in [false, true]) {
    testWidgets('«Ещё»: AI-агент доступен на узком экране, новый вид: $fresh', (t) async {
      SharedPreferences.setMockInitialValues({'uib_toured': true, 'uib_look_fresh': fresh});
      await loadFonts();
      t.view.devicePixelRatio = 1;
      t.view.physicalSize = const Size(320, 568);
      addTearDown(t.view.reset);
      addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
      final requests = <String>[];
      final overview = {
        'account': 'Студент',
        'eligible': true,
        'clients': [
          {'id': 'claude', 'name': 'Claude', 'manual_ready': true},
        ],
        'mcp_url': 'https://example.test/mcp',
        'connections': <Map<String, String>>[],
        'history': [],
      };
      final api = fakeApi(
        requests: requests,
        overrides: {
          'GET /api/meta': {'features': {'design2': true, 'design3': 'opt'}},
          'GET /api/my-ai': overview,
        },
      );
      await t.pumpWidget(UiboApp(api: api, design2: true, look: Look(fresh: fresh)));
      await settle(t);
      await t.tap(find.bySemanticsLabel('Ещё'));
      await settle(t);
      expect(find.byKey(const ValueKey('more:fresh')), fresh ? findsOneWidget : findsNothing);
      final entry = find.byKey(const Key('more:my-ai'));
      await t.scrollUntilVisible(entry, 230, scrollable: find.byType(Scrollable).first);
      await settle(t);
      final label = find.descendant(of: entry, matching: find.text('Подключить AI-агента'));
      expect(label.hitTestable(), findsOneWidget);
      final entryWidget = t.widget(entry);
      final entryWidth = t.getSize(entry).width;
      final appearance = find.byKey(const Key('more:theme'));
      final security = find.byKey(const Key('more:security'));
      expect(t.getTopLeft(appearance).dy, lessThan(t.getTopLeft(entry).dy));
      expect(t.getTopLeft(entry).dy, lessThan(t.getTopLeft(security).dy));

      await t.tap(entry.hitTestable());
      await settle(t);
      expect(find.text(FitWords.glue('Подключение AI-агента')), findsOneWidget);
      expect(find.text('Аккаунт: Студент'), findsOneWidget);

      final messenger = t.binding.defaultBinaryMessenger;
      final copied = <String>[];
      messenger.setMockMethodCallHandler(SystemChannels.platform, (call) async {
        if (call.method == 'Clipboard.setData') copied.add((call.arguments as Map)['text'] as String);
        return null;
      });
      addTearDown(() => messenger.setMockMethodCallHandler(SystemChannels.platform, null));
      final launched = <String>[];
      const launcher = MethodChannel('plugins.flutter.io/url_launcher');
      messenger.setMockMethodCallHandler(launcher, (call) async {
        if (call.method == 'launch') launched.add((call.arguments as Map)['url'] as String);
        return true;
      });
      addTearDown(() => messenger.setMockMethodCallHandler(launcher, null));

      await t.tap(find.text('Claude').hitTestable());
      await settle(t);
      final steps = [for (var i = 1; i <= 3; i++) find.textContaining(RegExp('^$i[.] '))];
      expect(t.getTopLeft(steps[0]).dy, lessThan(t.getTopLeft(steps[1]).dy));
      expect(t.getTopLeft(steps[1]).dy, lessThan(t.getTopLeft(steps[2]).dy));
      final settings = find.widgetWithText(FilledButton, 'Открыть настройки Claude');
      await t.ensureVisible(settings);
      await settle(t);
      await t.tap(settings.hitTestable());
      await settle(t);
      expect(launched, ['https://claude.ai/customize/connectors#no_universal_links']);
      for (final (action, message) in [
        ('Скопировать адрес', 'Адрес скопирован'),
        ('Скопировать Client ID', 'Client ID скопирован'),
      ]) {
        final button = find.widgetWithText(TextButton, action);
        await t.ensureVisible(button);
        await settle(t);
        await t.tap(button.hitTestable());
        await settle(t);
        expect(find.text(message), findsOneWidget);
        expect(
          find.ancestor(
            of: find.text(message),
            matching: find.byWidgetPredicate((widget) => widget is Semantics && widget.properties.liveRegion == true),
          ),
          findsOneWidget,
        );
      }
      expect(copied, ['https://example.test/mcp', 'claude']);
      await t.scrollUntilVisible(find.byTooltip('Назад'), -240, scrollable: find.byType(Scrollable).first);
      await settle(t);

      (overview['connections'] as List).add({'client': 'qwen', 'scopes': 'study.read'});
      await t.tap(find.byTooltip('Назад').hitTestable());
      await settle(t);
      await t.scrollUntilVisible(entry, 200, scrollable: find.byType(Scrollable).first);
      await settle(t);
      expect(find.descendant(of: entry, matching: find.text('Подключить AI-агента')), findsOneWidget);
      expect(label, findsOneWidget);
      expect(requests.where((request) => request == 'GET /api/my-ai'), hasLength(1));

      // Проверяем ту же плитку отдельно от нижней панели и ачивок оболочки.
      t.platformDispatcher.textScaleFactorTestValue = 2;
      await t.pumpWidget(_wrap(Scaffold(body: Center(child: SizedBox(width: entryWidth, child: entryWidget)))));
      expect(t.getSize(entry).width, entryWidth);
      await settle(t);
      expect(label.hitTestable(), findsOneWidget);
      final paragraph = t.renderObject<RenderParagraph>(label);
      expect(paragraph.didExceedMaxLines, isFalse);
      final firstWord = paragraph.getBoxesForSelection(
        const TextSelection(baseOffset: 0, extentOffset: 'Подключить'.length),
      );
      expect(firstWord.map((box) => box.top).toSet(), hasLength(1));
      expect(t.widget<Text>(label).style?.fontSize, 15);
      expect(t.getTopLeft(label).dx, greaterThanOrEqualTo(0));
      expect(t.getTopRight(label).dx, lessThanOrEqualTo(320));
    });
  }

  testWidgets('«Ещё»: предмет по выбору — «Хожу» уходит на сервер', (t) async {
    SharedPreferences.setMockInitialValues({'uib_toured': true});
    phone(t);
    final bodies = <String, Object?>{};
    final api = fakeApi(
      bodies: bodies,
      overrides: {
        'GET /api/optional': {
          'pending': ['Военная кафедра'],
          'answers': {},
        },
      },
    );
    await t.pumpWidget(UiboApp(api: api));
    await settle(t);
    await t.tap(find.bySemanticsLabel('Ещё'));
    await settle(t);
    await t.ensureVisible(find.text('Хожу'));
    await settle(t);
    await t.tap(find.text('Хожу'));
    await settle(t);
    expect(bodies['POST /api/optional'], {'subject': 'Военная кафедра', 'attend': true});
    expect(find.text('Хожу — пары в расписании'), findsOneWidget);
    await t.scrollUntilVisible(find.text('Уведомления'), -240, scrollable: find.byType(Scrollable).first);
    await settle(t);
    expect(find.text('Уведомления'), findsOneWidget);
    expect(find.text('Безопасность'), findsOneWidget);
  });
}
