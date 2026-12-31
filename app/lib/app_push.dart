// Пуши своего приложения (сервер — app_push.py): Android — FCM (Google) или
// RuStore, iPhone — APNs. Содержимое шифруется (152-ФЗ): телефон делает свой
// случайный ключ AES-256 и отдаёт его серверу вместе с токеном устройства,
// сервер шлёт только шифротекст {v, e}. Расшифровывает и показывает
// уведомление сам телефон, нативно: Android — сервисы в
// android/app/src/main/kotlin/ru/uiboshki/app/push, iPhone — Notification
// Service Extension (ios/KapibaraNotify, docs/app-push.md). Ключ лежит в
// хранилище приложения (Android) и в связке ключей (iPhone) — Dart его только
// создаёт и передаёт.
import 'dart:async';
import 'dart:convert';
import 'dart:math';

import 'package:crypto/crypto.dart' show sha256;
import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'api/api.dart';

/// Телефон: что умеет сборка, разрешение, токен, ключ, нажатое уведомление.
/// На телефоне — канал uiboshki/push, тесты подменяют.
abstract class PushDevice {
  /// Какие сервисы доставки есть в этой сборке и на этом телефоне.
  Future<Map<String, bool>> available();

  /// Спросить разрешение на уведомления; true — можно.
  Future<bool> permission();

  /// Разрешение уже есть (без вопроса).
  Future<bool> granted();

  /// Токен устройства у сервиса (fcm / rustore / apns); null — не выдали.
  Future<String?> token(String platform);

  /// Ключ AES-256 (base64) — туда, где его найдёт расшифровка.
  Future<void> setKey(String key);

  /// Стереть ключ и отозвать токен на телефоне.
  Future<void> clear(String? platform);

  /// Вкладка из нажатого уведомления, с которым открылось приложение.
  Future<String?> takeTab();

  /// Нажали уведомление, пока приложение открыто; сервис сменил токен.
  void listen({
    required void Function(String tab) onTab,
    required void Function(String platform, String token) onToken,
  });
}

class _ChannelDevice implements PushDevice {
  static const _ch = MethodChannel('uiboshki/push');

  @override
  Future<Map<String, bool>> available() async {
    final m = await _ch.invokeMapMethod<String, bool>('available');
    return m ?? const {};
  }

  @override
  Future<bool> permission() async => await _ch.invokeMethod<bool>('permission') ?? false;

  @override
  Future<bool> granted() async => await _ch.invokeMethod<bool>('granted') ?? false;

  @override
  Future<String?> token(String platform) => _ch.invokeMethod<String>('token', {'platform': platform});

  @override
  Future<void> setKey(String key) => _ch.invokeMethod<void>('setKey', {'key': key});

  @override
  Future<void> clear(String? platform) => _ch.invokeMethod<void>('clear', {'platform': platform});

  @override
  Future<String?> takeTab() => _ch.invokeMethod<String>('takeTab');

  @override
  void listen({
    required void Function(String tab) onTab,
    required void Function(String platform, String token) onToken,
  }) {
    _ch.setMethodCallHandler((call) async {
      final a = call.arguments;
      if (call.method == 'tab' && a is String) onTab(a);
      if (call.method == 'token' && a is Map) onToken('${a['platform']}', '${a['token']}');
    });
  }
}

class AppPush {
  /// null — пушей приложения на платформе нет (веб: там веб-пуш, web_push.dart).
  static PushDevice? device =
      !kIsWeb && (defaultTargetPlatform == TargetPlatform.android || defaultTargetPlatform == TargetPlatform.iOS)
      ? _ChannelDevice()
      : null;

  /// Команда для открытки. Адрес знает только приложение.
  static const newYearTab = 'newyear27';

  /// Вкладка или действие из нажатого уведомления.
  static final tab = ValueNotifier<String?>(null);

  static const _prefs = 'uib_app_push'; // platform, token, owner (нет у старых установок)

  /// Порядок: iPhone — APNs; Android — FCM, без сервисов Google — RuStore.
  static const order = ['apns', 'fcm', 'rustore'];

  static Future<Map<String, String>?> _saved() async {
    final raw = (await SharedPreferences.getInstance()).getString(_prefs);
    if (raw == null) return null;
    try {
      final saved = Map<String, String>.from(jsonDecode(raw) as Map);
      if (!order.contains(saved['platform']) || (saved['token'] ?? '').isEmpty) return null;
      return saved;
    } catch (_) {
      return null;
    }
  }

  static Future<void> _save(Map<String, String>? v) async {
    final p = await SharedPreferences.getInstance();
    final ok = v == null ? await p.remove(_prefs) : await p.setString(_prefs, jsonEncode(v));
    if (!ok) throw PushError('Не удалось сохранить настройку уведомлений');
  }

  /// Новый ключ AES-256 в base64 — свой на каждое включение.
  static String newKey([Random? rnd]) {
    final r = rnd ?? Random.secure();
    return base64Encode(List<int>.generate(32, (_) => r.nextInt(256)));
  }

  /// Какими сервисами можно слать на этот телефон: есть и в сборке, и на сервере.
  static Future<List<String>> platforms(Api api) async {
    final d = device;
    if (d == null) return const [];
    final here = await d.available();
    if (!here.values.any((v) => v)) return const []; // сборка без пушей — сервер не спрашиваем
    final server = Map<String, dynamic>.from((await api.get('/push/app'))['platforms'] as Map);
    return [
      for (final p in order)
        if (here[p] == true && server[p] == true) p,
    ];
  }

  static Future<String?> platform(Api api) async {
    final all = await platforms(api);
    return all.isEmpty ? null : all.first;
  }

  /// on / off / denied (запрещены в настройках телефона) / unsupported.
  static Future<String> state(Api api) async {
    try {
      final d = device;
      if (d == null) return 'unsupported';
      final op = _PushOperation(api, d, _change);
      final saved = await _saved();
      if (op.active && saved != null && op.owns(saved)) return 'on';
      if (await platform(api) == null) return 'unsupported';
      return 'off';
    } catch (_) {
      return 'unsupported';
    }
  }

  // One native identity per installation. A logout, deletion or a new explicit
  // choice invalidates pending work before any platform or network await.
  static int _change = 0, _listener = 0, _observation = 0;
  static (Api, int)? _attached;
  static (Api, int)? _leaving;
  static PushDevice? _draining;
  static Future<void>? _tail;
  static final _orphanClear = Expando<Future<void>>();

  // Serialize only writes. An outstanding permission prompt or device token
  // request must never prevent logout. Failures do not poison the next task.
  static Future<T> _write<T>(Future<T> Function() body) async {
    final prior = _tail;
    final done = Completer<void>();
    _tail = done.future;
    try {
      if (prior != null) await prior;
      return await body();
    } finally {
      if (identical(_tail, done.future)) _tail = null;
      done.complete();
    }
  }

  /// Включить только по явной команде и только для начавшего её входа.
  static Future<String> enable(Api api) async {
    final d = device;
    if (d == null) return 'unsupported';
    final op = _PushOperation(api, d, ++_change);
    if (!op.active) return 'off';
    final all = await platforms(api);
    if (!op.active) return 'off';
    if (all.isEmpty) return 'unsupported';
    final allowed = await d.permission();
    if (!op.active) return 'off';
    if (!allowed) {
      await disable(api);
      return 'denied';
    }
    Object? error;
    for (final platform in all) {
      if (!op.active) return 'off';
      String? token;
      try {
        token = await d.token(platform);
      } catch (e) {
        error = e;
        continue;
      }
      if (!op.active) return 'off';
      if (token != null && token.isNotEmpty) {
        return _register(op, platform, token);
      }
    }
    if (!op.active) return 'off';
    throw PushError(
      error is PlatformException ? (error.message ?? 'Телефон не выдал токен') : 'Телефон не выдал токен',
    );
  }

  /// Отключаем только эту установку. Смена входа запрещает сетевой запрос
  /// от имени нового пользователя, но локальный ключ всё равно нужно стереть.
  static Future<String> disable(Api api) async {
    final d = device;
    if (d == null) return 'off';
    final op = _PushOperation(api, d, ++_change);
    return _write(() async {
      String? platform;
      try {
        final saved = await _saved();
        platform = saved?['platform'];
        if (saved != null && op.sameSession && op.owns(saved)) {
          await _unsubscribe(api, platform!, saved['token']!);
        }
      } finally {
        await _erase(d, platform);
      }
      return 'off';
    });
  }

  static Future<void> _unsubscribe(Api api, String platform, String token) async {
    await api.post('/push/app/unsubscribe', {'platform': platform, 'token': token});
  }

  /// На время выхода ни старый слушатель, ни новый Shell не могут начать подписку.
  static Future<void> forget(Api api) async {
    _leaving = (api, api.sessionRevision.value);
    clearPendingTap();
    try {
      await disable(api);
    } catch (_) {
      // disable always clears local state, including on an offline logout.
    }
  }

  static Future<void> forgetLocal() async {
    ++_change;
    final d = device;
    if (d == null) return;
    try {
      await _write(() async {
        String? platform;
        try {
          platform = (await _saved())?['platform'];
        } finally {
          await _erase(d, platform);
        }
      });
    } catch (_) {}
  }

  static Future<void> _erase(PushDevice d, String? platform) async {
    try {
      await _save(null);
    } finally {
      if (platform != null) {
        await _clearKey(d, platform);
      } else {
        // A pre-upgrade setKey could have succeeded before saving preferences.
        // Do not block sign-out on an absent plugin. No later key can race
        // this cleanup, even when the new session starts immediately.
        _orphanClear[d] ??= _clearKey(d, null).whenComplete(() {
          _orphanClear[d] = null;
        });
      }
    }
  }

  static Future<void> _clearKey(PushDevice d, String? platform) async {
    try {
      await d.clear(platform);
    } catch (_) {}
  }

  /// A native token event is a hint, not proof of the token or its owner.
  /// Re-read the current token even if the notification itself was delayed.
  static Future<void> refresh(Api api, {String? platform}) async {
    final d = device;
    if (d == null) return;
    final op = _PushOperation(api, d, _change);
    if (!op.active) return;
    try {
      final saved = await _saved();
      if (!op.active || saved == null) return;
      if (!op.owns(saved)) {
        await forgetLocal();
        return;
      }
      final p = saved['platform']!;
      if (platform != null && platform != p) return;
      final observation = ++_observation;
      final allowed = await d.granted();
      if (!op.active || observation != _observation) return;
      if (!allowed) {
        await disable(api);
        return;
      }
      final token = await d.token(p);
      if (!op.active || observation != _observation || token == null || token.isEmpty) return;
      if (token == saved['token']) return;
      if (saved['owner'] == null) {
        // Old installations keep receiving with an unchanged token. On rotation
        // there is no proof of ownership, so require a fresh opt-in.
        await disable(api);
        return;
      }
      await _register(op, p, token, observation: observation);
    } catch (_) {}
  }

  static Future<String> _register(_PushOperation op, String platform, String token, {int? observation}) async {
    final clearing = _orphanClear[op.device];
    if (clearing != null) await _waitForClear(clearing);
    return _write(() async {
      if (!op.active || observation != null && observation != _observation) return 'off';
      // Cleanup may also have been queued just before this write.
      final pending = _orphanClear[op.device];
      if (pending != null) await _waitForClear(pending);
      if (!op.active) return 'off';
      if (observation != null) {
        final saved = await _saved();
        if (!op.active || saved == null || saved['owner'] != op.owner || saved['platform'] != platform) return 'off';
        if (token == saved['token']) return 'on';
      }
      final allowed = await op.device.granted();
      if (!op.active || observation != null && observation != _observation) return 'off';
      if (!allowed) {
        await _erase(op.device, platform);
        return 'denied';
      }
      final key = newKey();
      bool committed = false, sent = false;
      try {
        await op.device.setKey(key);
        if (!op.active) return 'off';
        sent = true;
        await op.api.post('/push/app/subscribe', {'platform': platform, 'token': token, 'key': key});
        if (!op.active) return 'off';
        await _save({'platform': platform, 'token': token, 'owner': op.owner});
        if (!op.active) return 'off';
        committed = true;
        return 'on';
      } finally {
        if (!committed) {
          await _erase(op.device, platform);
          if (sent && op.sameSession) {
            try {
              await _unsubscribe(op.api, platform, token);
            } catch (_) {}
          }
        }
      }
    });
  }

  // Ограничиваем только ожидание. Сам барьер снимает _erase после ответа телефона.
  static Future<void> _waitForClear(Future<void> pending) =>
      pending.timeout(const Duration(seconds: 3), onTimeout: () => throw _PushClearTimeout());

  /// При отсутствии входа очищаем и native pendingTab, и буфер Flutter.
  /// Удаление слушателя оставило бы последнее событие для следующего входа.
  static void clearPendingTap() {
    ++_listener;
    tab.value = null;
    final d = device;
    _draining = d;
    if (d == null) return;
    try {
      d.listen(onTab: (_) {}, onToken: (_, _) {});
      unawaited(d.takeTab().catchError((_) => null));
    } catch (_) {}
  }

  /// Shell после проверки входа. Сохранённый вход при холодном старте
  /// сохраняет и нажатие. Между аккаунтами старые команды не переносим.
  static Future<void> start(Api api) async {
    final d = device;
    if (d == null) return;
    final session = api.sessionRevision.value;
    if (_attached != (api, session)) {
      ++_change;
      _attached = (api, session);
    }
    final listener = ++_listener;
    bool current() =>
        listener == _listener &&
        identical(d, device) &&
        api.token != null &&
        api.sessionRevision.value == session &&
        _leaving != (api, session);
    if (!current()) return;
    try {
      if (identical(_draining, d)) {
        // Let the sink consume queued channel events before replacing it.
        await Future<void>.value();
        if (!current()) return;
        await d.takeTab();
        if (!current()) return;
        _draining = null;
      }
      var received = false;
      d.listen(
        onTab: (t) {
          if (!current() || t.isEmpty) return;
          received = true;
          tab.value = t;
          unawaited(d.takeTab().catchError((_) => null));
        },
        onToken: (platform, token) {
          if (current() && token.isNotEmpty) unawaited(refresh(api, platform: platform));
        },
      );
      final t = await d.takeTab();
      if (current() && !received && t != null && t.isNotEmpty) tab.value = t;
    } catch (_) {}
    if (current()) unawaited(refresh(api));
  }
}

class _PushOperation {
  final Api api;
  final PushDevice device;
  final int change;
  final int session;
  final String? _token;

  _PushOperation(this.api, this.device, this.change) : session = api.sessionRevision.value, _token = api.token;

  // A local, domain-separated session fingerprint. Never store the bearer or the push key in preferences.
  late final String owner = sha256.convert(utf8.encode('uiboshki/push/v1:$_token')).toString();

  bool get sameSession => _token != null && _token == api.token && session == api.sessionRevision.value;
  bool get active =>
      sameSession &&
      identical(device, AppPush.device) &&
      change == AppPush._change &&
      AppPush._leaving != (api, session);
  bool owns(Map<String, String> saved) => saved['owner'] == owner || saved['owner'] == null && session == 0;
}

class PushError implements Exception {
  final String message;
  const PushError(this.message);
  @override
  String toString() => message;
}

// errorText показывает только известное сообщение. Остальные ошибки плагина остаются скрытыми.
class _PushClearTimeout extends ApiError implements PushError {
  _PushClearTimeout() : super('Телефон ещё удаляет прежний ключ. Попробуй включить уведомления чуть позже.');
}
