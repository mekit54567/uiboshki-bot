// Два синтетических входа на одном телефоне. Ответами управляет сам тест.
import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:uiboshki/achievements/ui.dart' show appNavigator;
import 'package:uiboshki/api/api.dart';
import 'package:uiboshki/api/token_store.dart';
import 'package:uiboshki/main.dart';
import 'package:uiboshki/screens/login.dart';
import 'package:uiboshki/screens/shell.dart';
import 'package:uiboshki/screens/today.dart' show TodayScreen;
import 'package:uiboshki/theme/app_theme.dart';
import 'package:uiboshki/widget_data.dart';
import 'package:uiboshki/widgets/common.dart' show Loader;

import 'fake_api.dart';
import 'util.dart';
import 'widget_data_test.dart' show FakeSink, demoToday;

class _LockedBox extends MemoryBox {
  bool locked = false;

  @override
  Future<void> delete(String key) async {
    if (locked) throw PlatformException(code: 'locked');
    return super.delete(key);
  }

  @override
  Future<void> write(String key, String value) async {
    if (locked) throw PlatformException(code: 'locked');
    return super.write(key, value);
  }
}

http.Response _json(Object body, [int code = 200]) =>
    http.Response.bytes(utf8.encode(jsonEncode(body)), code, headers: {'content-type': 'application/json'});

FakeSink useWidgetSink() {
  final previous = HomeWidgets.sink;
  final sink = FakeSink();
  HomeWidgets.sink = sink;
  addTearDown(() async {
    await HomeWidgets.clear();
    HomeWidgets.sink = previous;
  });
  return sink;
}

void main() {
  setUp(() {
    SharedPreferences.setMockInitialValues({'uib_theme': 'dark', 'uib_design2': true, 'uib_toured': true});
    TokenStore.box = MemoryBox();
  });
  tearDown(() {
    TokenStore.box = null;
    Api.onOk = null;
  });

  testWidgets('при истечении входа закрываются также страницы поверх вкладок', (t) async {
    phone(t);
    final calls = <String>[];
    final api = fakeApi(requests: calls);
    await t.pumpWidget(UiboApp(api: api));
    await settle(t);
    final shell = t.widget<Shell>(find.byType(Shell));
    final response = Completer<String>();
    unawaited(
      appNavigator.currentState!.push<void>(
        MaterialPageRoute(
          builder: (_) => Scaffold(
            body: Column(
              children: [
                const Text('Документ первого аккаунта'),
                Expanded(
                  child: Loader<String>(
                    load: () => Api.cacheOnly ? Future.value('сохранённые баллы') : response.future,
                    onUnauthorized: shell.onUnauthorized,
                    builder: (_, data, _) => Text(data),
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
    await settle(t);
    expect(find.text('сохранённые баллы'), findsOneWidget);
    response.completeError(Unauthorized());
    await settle(t);
    expect(api.token, isNull);
    expect(calls.where((path) => path == 'POST /api/auth/logout'), hasLength(1));
    expect(find.byType(LoginScreen), findsOneWidget);
    expect(find.text('Документ первого аккаунта', skipOffstage: false), findsNothing);
    expect(find.text('сохранённые баллы', skipOffstage: false), findsNothing);
    expect(appNavigator.currentState!.canPop(), isFalse);
  });

  test('старый запрос оценок после выхода не возвращает данные первому экрану и в запас', () async {
    final old = Completer<http.Response>();
    final ok = <String>[];
    Api.onOk = (method, path, body, data) => ok.add(path);
    final api = Api(client: MockClient((req) async => req.method == 'POST' ? _json({}) : old.future))..token = 'first';
    const path = '/sdo/grades';
    final pending = api.get(path);
    await api.logout();
    old.complete(_json({'points': 47}));
    final value = await pending.catchError((_) => null);
    expect(await Api.fromCache(() => api.get(path)), isNull);
    expect(ok, isNot(contains(path)));
    expect(value, isNull);
  });

  test('прямая замена входа очищает файлы и чаты, но не настройки и не запас той же сессии', () async {
    final prefs = await SharedPreferences.getInstance();
    final api = Api(
      client: MockClient(
        (_) async => _json({
          'items': ['private.pdf'],
        }),
      ),
    )..token = 'first';
    await api.get('/files');
    await prefs.setString('uib_cache:chats', 'private');
    await api.saveToken('first');
    expect(await Api.fromCache(() => api.get('/files')), isNotNull);
    await api.saveToken('second');
    expect(await Api.fromCache(() => api.get('/files')), isNull);
    expect(prefs.containsKey('uib_cache:chats'), isFalse);
    expect(prefs.getString('uib_theme'), 'dark');
  });

  testWidgets('ответ после таймаута не замещает уже сохранённые данные другого аккаунта', (t) async {
    final old = Completer<http.Response>();
    var slow = false;
    final api = Api(
      client: MockClient((req) async {
        if (req.method == 'POST') return _json({});
        if (req.headers['Authorization'] == 'Bearer second') return _json({'mine': 'second'});
        return slow ? old.future : _json({'mine': 'first'});
      }),
    )..token = 'first';
    const path = '/pulse/status';
    await api.get(path);
    await t.pump();
    slow = true;
    final pending = api.get(path);
    await t.pump(Api.timeout + const Duration(milliseconds: 1));
    expect(await pending, {'mine': 'first'});
    await api.logout();
    await api.saveToken('second');
    await api.get(path);
    await t.pump();
    old.complete(_json({'mine': 'first-late'}));
    await t.pump();
    expect(await Api.fromCache(() => api.get(path)), {'mine': 'second'});
  });

  test('запоздалый 401 предыдущей сессии не отправляет новый аккаунт на выход', () async {
    final old = Completer<http.Response>();
    final api = Api(client: MockClient((_) => old.future))..token = 'first';
    final pending = api.get('/me');
    await api.saveToken('second');
    old.complete(_json({}, 401));
    await expectLater(pending, throwsA(isA<ApiError>()));
    expect(api.token, 'second');
  });

  test('ответ прежней группы не возвращается после выбора другой', () async {
    final old = Completer<http.Response>();
    final api = Api(
      client: MockClient((r) async {
        if (r.method == 'POST') {
          return _json({
            'group': {'id': 2},
          });
        }
        return old.future;
      }),
    )..token = 'student';
    final pending = api.get('/today');
    await api.post('/me/group', {'id': 2});
    old.complete(
      _json({
        'lessons': ['old'],
      }),
    );
    await expectLater(pending, throwsA(isA<ApiError>()));
    expect(await Api.fromCache(() => api.get('/today')), isNull);
  });

  test('ответ предыдущего выхода не сбрасывает новый вход', () async {
    final old = Completer<http.Response>();
    final api = Api(client: MockClient((_) => old.future))..token = 'first';
    final pending = api.logout();
    await api.saveToken('second');
    old.complete(_json({}));
    await pending;
    expect(api.token, 'second');
    final restarted = Api();
    await restarted.load();
    expect(restarted.token, 'second');
  });

  test('вложение прежнего аккаунта не возвращается после смены входа', () async {
    final old = Completer<http.Response>();
    final api = Api(client: MockClient((_) => old.future))..token = 'first';
    final pending = api.download('https://files.test/doc');
    await api.saveToken('second');
    old.complete(http.Response.bytes([1, 2, 3], 200));
    await expectLater(pending, throwsA(isA<ApiError>()));
  });

  test('после нового запуска с тем же входом офлайн доступны свои баллы', () async {
    final api = Api(client: MockClient((_) async => _json({'points': 47})));
    await api.saveToken('student');
    await api.get('/sdo/grades');
    await Future<void>.delayed(Duration.zero);
    final next = Api(client: MockClient((_) async => throw http.ClientException('нет сети')));
    await next.load();
    expect(next.token, 'student');
    expect(await next.get('/sdo/grades'), {'points': 47});
  });

  testWidgets('«Сегодня» не возвращает виджет после очистки, пока ждёт данные недели', (t) async {
    phone(t);
    final sink = useWidgetSink();
    final week = Completer<http.Response>();
    final api = Api(
      client: MockClient((req) async {
        if (req.url.path.endsWith('/week')) return week.future;
        if (req.url.path.endsWith('/today')) return _json({'lessons': []});
        return _json({});
      }),
    )..token = 'first';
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
    expect(sink.ops, isEmpty);
    await api.saveToken('second');
    await HomeWidgets.clear();
    week.complete(_json({}));
    await settle(t);
    expect(sink.ops, ['clear']);
  });

  testWidgets('при старте без входа офлайн стирается оставшееся расписание виджета', (t) async {
    phone(t);
    final sink = useWidgetSink();
    final api = fakeApi(token: null, offline: () => true);
    await HomeWidgets.fromToday(fakeApi(), '2026-10-08', demoToday());
    expect(sink.ops, ['save']);
    await t.pumpWidget(UiboApp(api: api, design2: true));
    await settle(t);
    expect(find.byType(LoginScreen), findsOneWidget);
    await HomeWidgets.fromDeadlines([]);
    expect(sink.ops, ['save', 'clear']);
  });

  testWidgets('смена входа без кнопки выхода стирает виджет, повтор того же входа сохраняет его', (t) async {
    phone(t);
    final sink = useWidgetSink();
    final api = fakeApi(
      overrides: {
        'GET /api/meta': {
          'features': {'design2': true, 'design3': 'off'},
        },
      },
    );
    await t.pumpWidget(UiboApp(api: api, design2: true));
    await settle(t);
    expect(sink.ops.last, 'save');
    await api.saveToken(api.token);
    expect(sink.ops.last, 'save');
    await api.saveToken('second');
    await HomeWidgets.fromDeadlines([]);
    expect(sink.ops.last, 'clear');
  });

  testWidgets('при смене группы виджет очищается, даже когда свежее расписание недоступно', (t) async {
    phone(t);
    final sink = useWidgetSink();
    var offline = false;
    final api = fakeApi(
      offline: () => offline,
      overrides: {
        'GET /api/meta': {
          'features': {'design2': true, 'design3': 'off'},
        },
      },
    );
    await t.pumpWidget(UiboApp(api: api, design2: true));
    await settle(t);
    expect(sink.ops.last, 'save');
    await api.post('/me/group', {'id': 2});
    offline = true;
    await settle(t);
    expect(sink.ops.last, 'clear');
    expect(await Api.fromCache(() => api.get('/today')), isNull);
  });

  test('очистка виджета во время загрузки завтрашнего дня окончательна', () async {
    final previous = HomeWidgets.sink;
    final sink = FakeSink(widgets: 1);
    HomeWidgets.sink = sink;
    addTearDown(() async {
      await HomeWidgets.clear();
      HomeWidgets.sink = previous;
    });
    final request = Completer<void>();
    final old = Completer<http.Response>();
    final api = Api(
      client: MockClient((r) {
        request.complete();
        return old.future;
      }),
    )..token = 'first';
    final pending = HomeWidgets.fromToday(api, '2026-10-08', demoToday());
    await request.future;
    await HomeWidgets.clear();
    old.complete(_json({'lessons': []}));
    await pending;
    await HomeWidgets.fromDeadlines([]);
    expect(sink.ops, ['clear']);
    expect(sink.saved, isEmpty);
  });

  for (final replacement in <String?>[null, 'second']) {
    test('хранилище недоступно при смене входа на $replacement, старый токен не оживает', () async {
      final box = _LockedBox();
      TokenStore.box = box;
      final api = Api();
      await api.saveToken('first');
      box.locked = true;
      await api.saveToken(replacement);
      box.locked = false;
      final next = Api();
      await next.load();
      expect(next.token, replacement);
      expect(box.data['uib_token'], replacement);
    });
  }
}
