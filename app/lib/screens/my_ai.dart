import 'package:flutter/material.dart';
import 'package:url_launcher/url_launcher.dart';

import '../api/api.dart';
import '../theme/app_theme.dart';
import '../theme/tokens.dart';
import '../widgets/common.dart';
import 'files.dart' show BackRow;

class MyAiScreen extends StatefulWidget {
  final Api api;
  const MyAiScreen({super.key, required this.api});

  @override
  State<MyAiScreen> createState() => _MyAiScreenState();
}

class _MyAiScreenState extends State<MyAiScreen> with WidgetsBindingObserver {
  late Future<dynamic> _data;
  String? _busy;
  static const rights = {
    'study.read': 'Учебные данные',
    'files.read': 'Файлы и лекции',
    'settings.write': 'Личные настройки',
    'submit.write': 'Сдача работ',
  };

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _data = widget.api.get('/my-ai');
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) _reload();
  }

  void _reload() {
    setState(() {
      _data = widget.api.get('/my-ai');
    });
  }

  Future<void> _revoke(String id, [String? scope]) async {
    setState(() => _busy = id);
    try {
      await widget.api.delete('/my-ai/$id${scope == null ? '' : '?remove_scope=$scope'}');
      if (mounted) _reload();
    } catch (e) {
      if (mounted) showToast(context, '$e', kind: ToastKind.error);
    } finally {
      if (mounted) setState(() => _busy = null);
    }
  }

  String date(dynamic seconds) =>
      DateTime.fromMillisecondsSinceEpoch((seconds as int) * 1000).toLocal().toString().substring(0, 16);

  @override
  Widget build(BuildContext context) => Scaffold(
    body: Backdrop(
      child: SafeArea(
        child: ListView(
          padding: const EdgeInsets.only(bottom: Space.xxl),
          children: [
            const BackRow(),
            ScreenTitle(
              title: 'Мой ИИ',
              trailing: IconButton(
                icon: const Icon(Icons.refresh),
                tooltip: 'Обновить',
                onPressed: _reload,
              ),
            ),
            FutureBuilder<dynamic>(
              future: _data,
              builder: (context, snap) {
                if (snap.connectionState != ConnectionState.done) {
                  return const Center(child: CircularProgressIndicator());
                }
                if (snap.hasError) {
                  final error = snap.error!;
                  return Notice(
                    title: 'Не удалось загрузить подключения',
                    text: error is ApiError && error.status == 404
                        ? 'Раздел пока недоступен на сервере. Попробуй позже.'
                        : error is Unauthorized ? 'Сессия закончилась. Войди в Капибару ещё раз.' : errorText(error),
                    retryLabel: 'Повторить',
                    onRetry: _reload,
                  );
                }
                return _connections(context, snap.data as Map);
              },
            ),
          ],
        ),
      ),
    ),
  );

  Widget _connections(BuildContext context, Map data) {
    final s = AppStyle.of(context);
    final grants = {for (final g in data['connections']) g['client']: g};
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: Space.l),
      child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
        Text('Аккаунт: ${data['account']}', style: s.body(16)),
        if (data['eligible'] != true) const Text('Подключение сейчас недоступно.'),
        if (data['promo_end'] != null && data['promo_end'] * 1000 > DateTime.now().millisecondsSinceEpoch)
          Text('Общий период доступа до ${date(data['promo_end'])}'),
        for (final p in data['clients']) ...[
          const SizedBox(height: Space.m),
          Tile(child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
            Text(p['name'], style: s.name(18)),
            const SizedBox(height: Space.xs),
            Text(p['details'], style: s.body(15, color: s.p.muted)),
            if (data['eligible'] == true && p['manual'] == true) ...[
              Text('В настройках удалённого MCP укажи адрес сервера и Client ID ${p['id']}.'),
              SelectableText(data['mcp_url']),
            ],
            if (data['eligible'] == true && p['url'] != null)
              TextButton(onPressed: () async {
                final ok = await launchUrl(Uri.parse(p['url']), mode: LaunchMode.externalApplication);
                if (!ok && context.mounted) {
                  showToast(context, 'Не удалось открыть приложение ИИ', kind: ToastKind.error);
                }
              }, child: Text(grants.containsKey(p['id']) ? 'Открыть ИИ' : 'Подключить')),
            if (grants[p['id']] case final Map g) ...[
              if (g['last_used'] != null) Text('Последнее обращение: ${date(g['last_used'])}'),
              for (final scope in (g['scopes'] as String).split(' '))
                if (scope.endsWith('.write'))
                  TextButton(onPressed: _busy == null ? () => _revoke(p['id'], scope) : null,
                    child: Text('Отключить: ${rights[scope]}'))
                else Text(rights[scope] ?? scope),
              TextButton(onPressed: _busy == null ? () => _revoke(p['id']) : null,
                child: const Text('Отозвать подключение')),
            ],
          ])),
        ],
        if ((data['history'] as List).isNotEmpty) const Section('Последние действия'),
        for (final h in data['history']) ListTile(title: Text('${h['client']} · ${h['tool']}'),
          subtitle: Text('${date(h['created'])} · ${h['state']}')),
      ]),
    );
  }
}
