import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:uiboshki/app_push.dart';
import 'package:uiboshki/main.dart';
import 'package:uiboshki/screens/notify_fresh.dart';
import 'package:uiboshki/screens/push_ask.dart';
import 'package:uiboshki/screens/shell.dart';
import 'package:uiboshki/screens/tour.dart';

import 'app_push_test.dart' show FakeDevice;
import 'fake_api.dart';
import 'util.dart';

const _url = 'https://www.uiboshki.ru/site/new-year-2027.html';

Future<void> _lifecycle(AppLifecycleState state) async {
  await TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger.handlePlatformMessage(
    SystemChannels.lifecycle.name,
    const StringCodec().encodeMessage(state.toString()),
    null,
  );
}

void main() {
  setUpAll(loadFonts);
  setUp(() {
    SharedPreferences.setMockInitialValues({'uib_toured': true, pushAskedKey: true});
    final device = AppPush.device;
    final open = Shell.openCard;
    AppPush.device = null;
    addTearDown(() {
      Shell.openCard = open;
      AppPush.device = device;
      AppPush.tab.value = null;
    });
  });

  testWidgets('холодный старт из пуша и повтор после возврата сохраняют тур', (t) async {
    phone(t);
    SharedPreferences.setMockInitialValues({pushAskedKey: true});
    final device = FakeDevice()..pendingTab = 'newyear27';
    AppPush.device = device;
    final opened = <String>[];
    Shell.openCard = (uri) async {
      opened.add(uri.toString());
      return true;
    };
    await _lifecycle(AppLifecycleState.inactive);
    await t.pumpWidget(UiboApp(api: fakeApi()));
    await settle(t);
    expect(device.pendingTab, isNull);
    expect(opened, isEmpty);
    expect(find.byType(TourOverlay), findsOneWidget);
    await _lifecycle(AppLifecycleState.resumed);
    await settle(t);
    expect(opened, [_url]);
    device.onTab!('newyear27');
    await settle(t);
    expect(opened, [_url, _url]);
    expect(find.byType(TourOverlay), findsOneWidget);
  });

  testWidgets('лента открывает только известную открытку и остаётся под ней', (t) async {
    phone(t);
    expect(inboxAction('newyear27?url=https://example.org'), isNull);
    final api = fakeApi(
      overrides: {
        'GET /api/inbox': {
          'items': [
            {
              'id': 42,
              'title': 'С Новым годом!',
              'tab': 'newyear27',
              'url': 'https://example.org',
              'at': '2027-01-01T10:00:00+03:00',
            },
          ],
        },
      },
    );
    final opened = <String>[];
    final first = Completer<bool>();
    Shell.openCard = (uri) async {
      opened.add(uri.toString());
      if (opened.length == 1) return first.future;
      if (opened.length == 2) throw PlatformException(code: 'no_browser');
      return true;
    };
    await t.pumpWidget(UiboApp(api: api));
    await settle(t);
    final nav = Navigator.of(t.element(find.byType(Shell)));
    unawaited(nav.push<void>(MaterialPageRoute<void>(builder: (_) => InboxScreen(api: api))));
    await settle(t);
    final card = find.byKey(const Key('inbox:42'));
    expect(find.text('Открыть открытку'), findsOneWidget);
    await t.tap(card);
    await t.tap(card);
    expect(opened, [_url]);
    first.complete(false);
    await settle(t);
    expect(find.textContaining('Не удалось открыть открытку'), findsOneWidget);
    await t.tap(card);
    await settle(t);
    expect(find.textContaining('Не удалось открыть открытку'), findsOneWidget);
    await t.tap(card);
    await settle(t);
    expect(opened, [_url, _url, _url]);
    expect(card, findsOneWidget);
    AppPush.tab.value = 'week';
    await settle(t);
    expect(find.byType(InboxScreen), findsNothing);
    expect(opened, hasLength(3));
  });
}
