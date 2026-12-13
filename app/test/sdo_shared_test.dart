// Староста без своего входа ходит общей кукой из настроек бота (16.11):
// она протухла — экран «Вход в СДО» говорил «работает» и не давал подключить
// свой вход. Теперь статус честный, а свой вход можно подключить всегда.
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:uiboshki/screens/legal.dart';
import 'package:uiboshki/screens/sdo_connect.dart';
import 'package:uiboshki/theme/app_theme.dart';

import 'fake_api.dart';
import 'util.dart';

Widget host(Widget child) => AppStyle(
  p: Palette.depth,
  font: FontChoice.book,
  child: MaterialApp(home: child),
);

void main() {
  testWidgets('общий вход протух — честно «устарел» и кнопка своего входа', (t) async {
    SharedPreferences.setMockInitialValues({'uib_toured': true});
    phone(t);
    final api = fakeApi(
      overrides: const {
        'GET /api/sdo/status': {'state': 'expired', 'checked_at': null, 'shared': true},
      },
    );
    await t.pumpWidget(host(SdoConnectScreen(api: api, webLogin: true)));
    await settle(t);
    expect(find.text('Вход старосты устарел'), findsOneWidget);
    expect(find.text('Подключено, работает'), findsNothing);
    expect(find.text('Свой вход'), findsOneWidget);
    expect(find.text('Войти в СДО'), findsOneWidget);
    expect(find.text('Убрать вход'), findsNothing); // общий вход отсюда не убрать
  });

  testWidgets('общий вход жив — «работает», и всё равно можно подключить свой', (t) async {
    SharedPreferences.setMockInitialValues({'uib_toured': true});
    phone(t);
    final api = fakeApi(
      overrides: const {
        'GET /api/sdo/status': {'state': 'ok', 'checked_at': null, 'shared': true, 'materials_available': true},
      },
    );
    await t.pumpWidget(host(SdoConnectScreen(api: api, webLogin: true)));
    await settle(t);
    expect(find.text('Подключено, работает'), findsOneWidget);
    expect(find.text('Вход старосты из настроек бота'), findsOneWidget);
    expect(find.byKey(const Key('sdo-materials-share')), findsNothing);
    await t.scrollUntilVisible(find.text('Войти в СДО'), 200);
    expect(find.text('Свой вход'), findsOneWidget);
    expect(find.text('Отключить СДО'), findsNothing);
  });

  testWidgets('свой вход работает — подключать заново не предлагаем', (t) async {
    SharedPreferences.setMockInitialValues({'uib_toured': true});
    phone(t);
    final api = fakeApi(
      overrides: const {
        'GET /api/sdo/status': {'state': 'ok', 'checked_at': null},
      },
    );
    await t.pumpWidget(host(SdoConnectScreen(api: api, webLogin: true)));
    await settle(t);
    expect(find.text('Подключено, работает'), findsOneWidget);
    expect(find.text('Войти в СДО'), findsNothing);
    expect(find.text('Отключить СДО'), findsOneWidget);
    expect(find.byKey(const Key('sdo-materials-share')), findsNothing);
  });

  testWidgets('импорт материалов включается отдельным переключателем', (
    t,
  ) async {
    SharedPreferences.setMockInitialValues({'uib_toured': true});
    phone(t);
    final bodies = <String, Object?>{};
    const status = {
      'state': 'ok',
      'materials_available': true,
    };
    final api = fakeApi(
      bodies: bodies,
      overrides: const {
        'GET /api/sdo/status': {...status, 'materials_enabled': false},
        'POST /api/sdo/materials/share': {...status, 'materials_enabled': true},
      },
    );
    await t.pumpWidget(host(SdoConnectScreen(api: api)));
    await settle(t);

    final share = find.byKey(const Key('sdo-materials-share'));
    expect(t.widget<SwitchListTile>(share).value, false);
    await t.tap(find.descendant(of: share, matching: find.byType(Switch)));
    await settle(t);
    expect(bodies, {
      'POST /api/sdo/materials/share': {'share': true},
    });
    expect(t.widget<SwitchListTile>(share).value, true);
  });

  for (final optIn in [false, true]) {
    testWidgets('вход в СДО с отдельным согласием на импорт: $optIn', (
      t,
    ) async {
      SharedPreferences.setMockInitialValues({'uib_toured': true});
      phone(t);
      final bodies = <String, Object?>{};
      final api = fakeApi(
        bodies: bodies,
        overrides: const {
          'GET /api/sdo/status': {'state': 'off', 'materials_available': true},
          'POST /api/sdo/connect': {'state': 'ok', 'materials_available': true},
        },
      );
      await t.pumpWidget(
        host(
          SdoConnectScreen(
            api: api,
            webLogin: true,
            sdoLogin: (_) async => 'test-cookie',
          ),
        ),
      );
      await settle(t);

      final consentBox = find.descendant(
        of: find.byType(ConsentCheck),
        matching: find.byType(AnimatedContainer),
      );
      await t.scrollUntilVisible(consentBox, 100);
      await t.tap(consentBox);
      await t.pump();

      final optInTile = find.byKey(const Key('sdo-materials-opt-in'));
      await t.scrollUntilVisible(optInTile, 100);
      expect(t.widget<CheckboxListTile>(optInTile).value, false);
      if (optIn) {
        final checkbox = find.descendant(
          of: optInTile,
          matching: find.byType(Checkbox),
        );
        await t.scrollUntilVisible(checkbox, 100);
        await t.tap(checkbox);
        await t.pump();
      }

      final connect = find.text('Войти в СДО');
      await t.scrollUntilVisible(connect, 100);
      await t.tap(connect);
      await settle(t);
      expect(bodies['POST /api/sdo/connect'], {
        'cookie': 'test-cookie',
        'agree': true,
        'via': 'page',
        if (optIn) 'share_materials': true,
      });
    });
  }
}
