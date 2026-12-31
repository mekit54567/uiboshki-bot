import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:uiboshki/api/api.dart';
import 'package:uiboshki/api/token_store.dart';
import 'package:uiboshki/app_push.dart';
import 'package:uiboshki/main.dart';
import 'package:uiboshki/screens/login.dart';
import 'package:uiboshki/screens/notify.dart';
import 'package:uiboshki/screens/notify_fresh.dart';
import 'package:uiboshki/screens/push_ask.dart';
import 'package:uiboshki/screens/shell.dart';
import 'package:uiboshki/theme/app_theme.dart';

import 'app_push_test.dart' show FakeDevice;
import 'fake_api.dart';
import 'util.dart';

class _DelayedDevice extends FakeDevice {
  final firstTap = Completer<String?>();
  bool _first = true;

  @override
  Future<String?> takeTab() {
    if (!_first) return super.takeTab();
    _first = false;
    return firstTap.future;
  }
}

class _Pause<T> {
  final entered = Completer<void>();
  final resume = Completer<T>();

  Future<T> wait() {
    entered.complete();
    return resume.future;
  }
}

class _RaceDevice extends FakeDevice {
  String? bufferedTab;
  _Pause<bool>? permissionGate;
  _Pause<String?>? tokenGate;
  _Pause<void>? keyGate;
  _Pause<void>? clearGate;
  int permissionRequests = 0;
  int writes = 0;

  @override
  Future<bool> permission() {
    permissionRequests++;
    final gate = permissionGate;
    permissionGate = null;
    return gate?.wait() ?? super.permission();
  }

  @override
  Future<String?> token(String platform) {
    final gate = tokenGate;
    tokenGate = null;
    return gate?.wait() ?? super.token(platform);
  }

  @override
  Future<void> clear(String? platform) async {
    final gate = clearGate;
    clearGate = null;
    if (gate != null) await gate.wait();
    await super.clear(platform);
  }

  @override
  Future<void> setKey(String k) async {
    writes++;
    final gate = keyGate;
    keyGate = null;
    if (gate != null) await gate.wait();
    await super.setKey(k);
  }

  @override
  void listen({
    required void Function(String tab) onTab,
    required void Function(String platform, String token) onToken,
  }) {
    super.listen(onTab: onTab, onToken: onToken);
    final queued = bufferedTab;
    bufferedTab = null;
    // Flutter keeps one message before the first listener. Native takeTab cannot remove it.
    if (queued != null) scheduleMicrotask(() => this.onTab!(queued));
  }
}

class _Requests {
  final subscribed = <(String?, String)>[];
  final removed = <(String?, String)>[];
  _Pause<void>? subscribeGate;
  bool offline = false;

  late final api = Api(
    client: MockClient((req) async {
      if (req.method == 'GET') return http.Response('{"platforms":{"fcm":true}}', 200);
      final body = jsonDecode(req.body) as Map;
      final row = (req.headers['Authorization'], body['token'] as String);
      if (req.url.path.endsWith('/subscribe')) {
        subscribed.add(row);
        final gate = subscribeGate;
        subscribeGate = null;
        if (gate != null) await gate.wait();
      } else {
        expectSync(req.url.path, endsWith('/push/app/unsubscribe'));
        removed.add(row);
      }
      if (offline) throw http.ClientException('offline');
      return http.Response('{"ok":true}', 200);
    }),
  )..token = 'session-alpha';
}

Future<void> _turn() => Future<void>.delayed(Duration.zero);

void main() {
  setUpAll(loadFonts);
  setUp(() {
    SharedPreferences.setMockInitialValues({'uib_toured': true, pushAskedKey: true});
    final box = TokenStore.box;
    final device = AppPush.device;
    final open = Shell.openCard;
    TokenStore.box = MemoryBox();
    addTearDown(() {
      TokenStore.box = box;
      AppPush.device = device;
      AppPush.tab.value = null;
      Shell.openCard = open;
    });
  });

  testWidgets('нажатие между входами не переходит другому человеку и не блокирует его открытку', (t) async {
    phone(t);
    final device = FakeDevice()..pendingTab = 'newyear27';
    AppPush.device = device;
    final opened = <Uri>[];
    Shell.openCard = (uri) async {
      opened.add(uri);
      return true;
    };
    final api = fakeApi(
      token: 'first',
      overrides: {
        'GET /api/inbox': {
          'items': [
            {'id': 42, 'title': 'Спасибо за этот год', 'tab': 'newyear27', 'at': '2026-12-31T12:00:00+03:00'},
          ],
        },
      },
    );
    await t.pumpWidget(UiboApp(api: api));
    await settle(t);
    expect(opened, hasLength(1)); // холодный запуск с действующим входом
    final previousTap = device.onTab!;
    t.widget<Shell>(find.byType(Shell)).onLogout();
    await settle(t);
    expect(find.byType(LoginScreen), findsOneWidget);

    previousTap('newyear27'); // старое уведомление нажали на экране входа
    expect(AppPush.tab.value, isNull);
    device.pendingTab = 'newyear27'; // телефон мог также запомнить его для takeTab
    await api.saveToken('second');
    t.widget<LoginScreen>(find.byType(LoginScreen)).onDone();
    await settle(t);
    previousTap('newyear27'); // запоздалый вызов старого обработчика
    await settle(t);
    expect(opened, hasLength(1));
    expect(device.pendingTab, isNull);

    final nav = Navigator.of(t.element(find.byType(Shell)));
    unawaited(nav.push<void>(MaterialPageRoute<void>(builder: (_) => InboxScreen(api: api))));
    await settle(t);
    await t.tap(find.byKey(const Key('inbox:42')));
    await settle(t);
    expect(opened, hasLength(2));
    await api.saveToken('second'); // повторное сохранение того же входа
    device.onTab!('newyear27');
    await settle(t);
    expect(opened, hasLength(3));
    expect(AppPush.tab.value, isNull);
  });

  test('ответ takeTab от прошлого входа не вытесняет нажатие текущего пользователя', () async {
    final device = _DelayedDevice();
    AppPush.device = device;
    final api = fakeApi(token: 'first');
    final previous = AppPush.start(api);
    await api.saveToken('second');
    await AppPush.start(api);
    device.onTab!('week');
    expect(AppPush.tab.value, 'week');
    device.firstTap.complete('newyear27');
    await previous;
    expect(AppPush.tab.value, 'week');
  });

  testWidgets('первый вход после холодного старта не получает накопленный вызов Flutter', (t) async {
    phone(t);
    final device = _RaceDevice()
      ..bufferedTab = 'newyear27'
      ..pendingTab = 'newyear27';
    AppPush.device = device;
    final opened = <Uri>[];
    Shell.openCard = (uri) async {
      opened.add(uri);
      return true;
    };
    final api = fakeApi(token: null);
    await t.pumpWidget(UiboApp(api: api));
    await settle(t);
    expect(device.pendingTab, isNull);
    expect(device.bufferedTab, isNull);
    final sink = device.onTab!;
    await api.saveToken('second');
    t.widget<LoginScreen>(find.byType(LoginScreen)).onDone();
    await settle(t);
    sink('newyear27');
    await settle(t);
    expect(opened, isEmpty);
    device.onTab!('newyear27');
    await settle(t);
    expect(opened, hasLength(1));
  });

  test('на холодном старте с входом одинаковые события Flutter и телефона открываются один раз', () async {
    final d = _RaceDevice()
      ..bufferedTab = 'newyear27'
      ..pendingTab = 'newyear27';
    AppPush.device = d;
    final opened = <String>[];
    void read() {
      final tab = AppPush.tab.value;
      if (tab == null) return;
      opened.add(tab);
      AppPush.tab.value = null;
    }

    AppPush.tab.addListener(read);
    addTearDown(() => AppPush.tab.removeListener(read));
    await AppPush.start(fakeApi());
    await _turn();
    expect(opened, ['newyear27']);
  });

  test('новое нажатие важнее задержанного takeTab в том же входе', () async {
    final d = _DelayedDevice();
    AppPush.device = d;
    final pending = AppPush.start(fakeApi());
    d.onTab!('week');
    d.firstTap.complete('newyear27');
    await pending;
    await _turn();
    expect(AppPush.tab.value, 'week');
  });

  test('выход не ждёт разрешения и не включает пуши за следующий вход', () async {
    final requests = _Requests();
    final d = _RaceDevice();
    AppPush.device = d;
    final gate = _Pause<bool>();
    d.permissionGate = gate;
    final result = AppPush.enable(requests.api);
    await gate.entered.future;
    await AppPush.forget(requests.api);
    await requests.api.saveToken('session-beta');
    gate.resume.complete(true);
    expect(await result, 'off');
    expect(requests.subscribed, isEmpty);
    expect(d.key, isNull);
    expect(d.writes, 0);
  });

  test('выход во время запроса токена не меняет новую подписку и не трогает другие устройства', () async {
    final requests = _Requests();
    final api = requests.api;
    final d = _RaceDevice();
    AppPush.device = d;
    final first = d.tok;
    expect(await AppPush.enable(api), 'on');
    final gate = _Pause<String?>();
    d.tokenGate = gate;
    final pending = AppPush.refresh(api);
    await gate.entered.future;
    await AppPush.forget(api);
    await api.saveToken('session-beta');
    d.tok = 'new-device-token';
    expect(await AppPush.enable(api), 'on');
    final activeKey = d.key;
    gate.resume.complete('delayed-token');
    await pending;
    expect(requests.removed, [('Bearer session-alpha', first)]);
    expect(requests.subscribed, [('Bearer session-alpha', first), ('Bearer session-beta', d.tok)]);
    expect(d.key, activeKey);
    expect(await AppPush.state(api), 'on');
  });

  test('смена входа во время записи ключа при ротации не отправляет подписку за новый профиль', () async {
    final requests = _Requests();
    final api = requests.api;
    final d = _RaceDevice();
    AppPush.device = d;
    await AppPush.enable(api);
    await AppPush.start(api);
    await _turn();
    final gate = _Pause<void>();
    d.keyGate = gate;
    d.tok = 'replacement';
    d.onToken!('fcm', d.tok);
    await gate.entered.future;
    await api.saveToken('session-beta');
    gate.resume.complete();
    await _turn();
    expect(requests.subscribed, hasLength(1));
    expect(d.key, isNull);
    expect(await AppPush.state(api), 'off');
  });

  test('поздний HTTP-ответ после смены профиля не сохраняет ключ или разрешение', () async {
    final requests = _Requests();
    final api = requests.api;
    final d = _RaceDevice();
    AppPush.device = d;
    final gate = _Pause<void>();
    requests.subscribeGate = gate;
    final result = AppPush.enable(api);
    await gate.entered.future;
    await api.saveToken('session-beta');
    gate.resume.complete();
    await expectLater(result, throwsA(isA<ApiError>()));
    expect(requests.subscribed, [('Bearer session-alpha', d.tok)]);
    expect(requests.removed, isEmpty);
    expect(d.key, isNull);
    expect((await SharedPreferences.getInstance()).getString('uib_app_push'), isNull);
  });

  test('отмена во время регистрации удаляет именно начатую подписку', () async {
    final requests = _Requests();
    final api = requests.api;
    final d = _RaceDevice();
    AppPush.device = d;
    final gate = _Pause<void>();
    requests.subscribeGate = gate;
    final result = AppPush.enable(api);
    await gate.entered.future;
    final revoke = AppPush.disable(api);
    gate.resume.complete();
    expect(await result, 'off');
    expect(await revoke, 'off');
    expect(requests.removed, [('Bearer session-alpha', d.tok)]);
    expect(d.key, isNull);
    expect(await AppPush.state(api), 'off');
  });

  test('отозванное разрешение и отказ сети стирают ключ, подписка не восстанавливается', () async {
    final requests = _Requests();
    final api = requests.api;
    final d = _RaceDevice();
    AppPush.device = d;
    await AppPush.enable(api);
    final old = d.tok;
    d.allow = false;
    d.tok = 'replacement';
    requests.offline = true;
    await AppPush.refresh(api);
    expect(d.key, isNull);
    requests.offline = false;
    d.allow = true;
    await AppPush.refresh(api);
    expect(requests.removed, [('Bearer session-alpha', old)]);
    expect(requests.subscribed, hasLength(1));
    expect(await AppPush.state(api), 'off');
    expect(d.permissionRequests, 1);
  });

  test('после ротации поздний токен и другой провайдер не вытесняют текущий', () async {
    final requests = _Requests();
    final d = _RaceDevice();
    AppPush.device = d;
    final api = requests.api;
    await AppPush.enable(api);
    final gate = _Pause<String?>();
    d.tokenGate = gate;
    final old = AppPush.refresh(api);
    await gate.entered.future;
    d.tok = 'latest-token';
    await AppPush.refresh(api);
    final key = d.key;
    gate.resume.complete('stale-token');
    await old;
    await AppPush.start(api);
    await _turn();
    d.onToken!('rustore', 'other');
    d.onToken!('fcm', 'stale-token');
    await _turn();
    expect(requests.subscribed, hasLength(2));
    expect(requests.subscribed.last.$2, d.tok);
    expect(d.key, key);
    expect(d.permissionRequests, 1);
    expect((await SharedPreferences.getInstance()).getString('uib_app_push'), isNot(contains('session-alpha')));
  });

  test('старый формат и прежний токен сохраняют рабочий ключ без новой регистрации', () async {
    final requests = _Requests();
    final d = _RaceDevice()..key = 'existing-device-key';
    AppPush.device = d;
    final prefs = await SharedPreferences.getInstance();
    final saved = jsonEncode({'platform': 'fcm', 'token': d.tok});
    await prefs.setString('uib_app_push', saved);
    await AppPush.start(requests.api);
    await _turn();
    expect(await AppPush.state(requests.api), 'on');
    expect(prefs.getString('uib_app_push'), saved);
    expect(d.key, 'existing-device-key');
    expect(d.permissionRequests, 0);
    expect(requests.subscribed, isEmpty);
    d.tok = 'rotated';
    await AppPush.refresh(requests.api);
    expect(d.key, isNull);
    expect(await AppPush.state(requests.api), 'off');
    expect(requests.subscribed, isEmpty);
    expect(d.permissionRequests, 0);
  });

  test('без подписки выход не ждёт канал, но новый ключ ждёт удаления осиротевшего старого', () async {
    final requests = _Requests();
    final api = requests.api;
    final gate = _Pause<void>();
    final d = _RaceDevice()
      ..key = 'orphan'
      ..clearGate = gate;
    AppPush.device = d;
    final logout = AppPush.forget(api);
    await gate.entered.future;
    await logout.timeout(const Duration(seconds: 2));
    await api.saveToken('session-beta');
    final registration = AppPush.enable(api);
    await _turn();
    expect(d.key, 'orphan');
    expect(d.writes, 0);
    expect(requests.subscribed, isEmpty);
    gate.resume.complete();
    expect(await registration, 'on');
    expect(d.log, ['clear']);
    expect(d.writes, 1);
    expect(d.key, isNot('orphan'));
    expect(requests.subscribed, [('Bearer session-beta', d.tok)]);
    expect(requests.removed, isEmpty);
  });

  testWidgets('тайм-аут не снимает барьер, после ответа телефона включение снова доступно', (t) async {
    final requests = _Requests();
    final api = requests.api;
    final gate = _Pause<void>();
    final d = _RaceDevice()
      ..key = 'orphan'
      ..clearGate = gate;
    AppPush.device = d;
    await AppPush.forgetLocal();
    expect(gate.entered.isCompleted, isTrue);
    for (var attempt = 0; attempt < 2; attempt++) {
      Object? failure;
      unawaited(
        AppPush.enable(api).then<void>(
          (_) => fail('Включение до ответа телефона'),
          onError: (Object e) {
            failure = e;
          },
        ),
      );
      await t.pump();
      await t.pump(const Duration(seconds: 2));
      expect(failure, isNull);
      await t.pump(const Duration(milliseconds: 1100));
      expect(failure, isA<PushError>());
      expect(errorText(failure!), 'Телефон ещё удаляет прежний ключ. Попробуй включить уведомления чуть позже.');
      expect(isOffline(failure!), isFalse);
      expect(d.key, 'orphan');
      expect(d.writes, 0);
      expect(requests.subscribed, isEmpty);
      expect((await SharedPreferences.getInstance()).getString('uib_app_push'), isNull);
    }
    expect(errorText(const PushError('provider detail')), isNot(contains('provider detail')));
    gate.resume.complete();
    await t.pump();
    expect(d.key, isNull);
    expect(requests.subscribed, isEmpty); // Без нового нажатия ничего не включаем.
    expect(await AppPush.enable(api), 'on');
    expect(d.writes, 1);
    expect(requests.subscribed, [('Bearer session-alpha', d.tok)]);
  });

  testWidgets('очистка, начавшаяся уже в очереди, не блокирует последующий выход', (t) async {
    final requests = _Requests();
    final api = requests.api;
    final first = _Pause<void>();
    final orphan = _Pause<void>();
    final d = _RaceDevice();
    AppPush.device = d;
    expect(await AppPush.enable(api), 'on');
    d.clearGate = first;
    final disabling = AppPush.disable(api);
    await t.pump();
    expect(first.entered.isCompleted, isTrue);
    d.clearGate = orphan;
    final reset = AppPush.forgetLocal();
    // Внешний барьер пуст. Обе операции ждут завершения первой очистки.
    final failed = expectLater(AppPush.enable(api), throwsA(isA<PushError>()));
    await t.pump();
    expect(d.permissionRequests, 2);
    expect(orphan.entered.isCompleted, isFalse);
    first.resume.complete();
    await t.pump();
    await disabling;
    await reset;
    expect(orphan.entered.isCompleted, isTrue);
    await t.pump(const Duration(seconds: 4));
    await failed;
    var left = false;
    unawaited(
      AppPush.forget(api).then((_) {
        left = true;
      }),
    );
    await t.pump();
    expect(left, isTrue);
    orphan.resume.complete();
    await t.pump();
    expect(requests.subscribed, hasLength(1));
    expect(d.writes, 1);
    expect(d.key, isNull);
  });

  testWidgets('экран уведомлений объясняет ожидание и позволяет включить после очистки', (t) async {
    phone(t);
    final bodies = <String, Object?>{};
    final api = fakeApi(
      bodies: bodies,
      overrides: {
        'GET /api/push/app': {
          'platforms': {'fcm': true},
        },
      },
    );
    final gate = _Pause<void>();
    final d = _RaceDevice()..clearGate = gate;
    AppPush.device = d;
    await AppPush.forgetLocal();
    await t.pumpWidget(
      AppStyle(
        p: Palette.depth,
        font: FontChoice.book,
        design2: true,
        child: MaterialApp(home: NotifyScreen(api: api)),
      ),
    );
    await settle(t);
    final button = find.byKey(const Key('notify:app_push'));
    await t.tap(button);
    await t.pump();
    await t.pump(const Duration(seconds: 4));
    await settle(t);
    expect(find.textContaining('Телефон ещё удаляет прежний ключ.'), findsOneWidget);
    expect(bodies.containsKey('POST /api/push/app/subscribe'), isFalse);
    expect(d.writes, 0);
    gate.resume.complete();
    await t.pump(const Duration(seconds: 6));
    await t.pump();
    await t.tap(button);
    await settle(t);
    expect(d.writes, 1);
    expect(bodies['POST /api/push/app/subscribe'], isNotNull);
  });

  test('перезапуск с тем же входом допускает ротацию, с другим входом нет', () async {
    final a = _Requests();
    final d = _RaceDevice();
    AppPush.device = d;
    await AppPush.enable(a.api);
    d.tok = 'rotated';
    final restart = _Requests();
    await AppPush.refresh(restart.api);
    expect(restart.subscribed, [('Bearer session-alpha', d.tok)]);
    expect(d.permissionRequests, 1);
    final b = _Requests();
    b.api.token = 'session-beta';
    d.tok = 'unexpected';
    await AppPush.refresh(b.api);
    expect(b.subscribed, isEmpty);
    expect(b.removed, isEmpty);
    expect(d.key, isNull);
    expect(await AppPush.state(b.api), 'off');
  });
}
