import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:url_launcher/url_launcher.dart';

import '../api/api.dart';
import '../theme/app_theme.dart';
import '../theme/tokens.dart';
import '../widgets/common.dart';
import 'files.dart' show BackRow;

class MyAiScreen extends StatefulWidget {
  static const title = 'ИИ-помощники';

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
              title: MyAiScreen.title,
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
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Text(
            'Подключи своего помощника, чтобы спрашивать о расписании, дедлайнах и баллах. '
            'Ты выбираешь, что ему доступно.',
            style: s.body(16),
          ),
          const SizedBox(height: Space.m),
          Text('Аккаунт: ${data['account']}', style: s.body(15, color: s.p.muted)),
          if (data['eligible'] != true) const Text('Подключение сейчас недоступно.'),
          if (data['promo_end'] != null && data['promo_end'] * 1000 > DateTime.now().millisecondsSinceEpoch)
            Text('Общий период доступа до ${date(data['promo_end'])}'),
          for (final p in data['clients']) ...[
            const SizedBox(height: Space.m),
            _clientTile(context, p, grants[p['id']], eligible: data['eligible'] == true, mcpUrl: data['mcp_url']),
          ],
          if ((data['history'] as List).isNotEmpty) const Section('Последние действия'),
          for (final h in data['history'])
            ListTile(
              title: Text('${h['client']} · ${h['tool']}'),
              subtitle: Text('${date(h['created'])} · ${h['state']}'),
            ),
        ],
      ),
    );
  }

  Future<void> _openLink(String url) async {
    final ok = await launchUrl(Uri.parse(url), mode: LaunchMode.externalApplication);
    if (!ok && mounted) {
      showToast(context, 'Не удалось открыть ссылку', kind: ToastKind.error);
    }
  }

  Widget _clientTile(BuildContext context, Map client, Map? grant, {required bool eligible, String? mcpUrl}) {
    final s = AppStyle.of(context);
    final id = client['id'] as String;
    final url = client['url'] as String?;
    final address = client['manual'] == true ? mcpUrl : null;
    final configured = address != null || url != null;
    final reconnect = id == 'chatgpt' && grant != null;
    final status = !eligible
        ? 'Доступ пока закрыт'
        : grant != null
        ? 'Подключено'
        : configured
        ? 'Можно подключить'
        : 'Подключение готовится';
    return Tile(
      padding: EdgeInsets.zero,
      child: ExpansionTile(
        key: PageStorageKey('my-ai:$id'),
        tilePadding: const EdgeInsets.symmetric(horizontal: Space.l, vertical: Space.xs),
        childrenPadding: const EdgeInsets.fromLTRB(Space.l, 0, Space.l, Space.l),
        shape: const Border(),
        collapsedShape: const Border(),
        title: Text(client['name'], style: s.name(18)),
        subtitle: Text(status, style: s.body(15, color: s.p.muted)),
        iconColor: s.p.muted,
        collapsedIconColor: s.p.muted,
        expandedCrossAxisAlignment: CrossAxisAlignment.start,
        children: [
          if (!eligible)
            Text('Подключение ещё не открыто для этого аккаунта.', style: s.body(15))
          else if (!configured && grant == null)
            Text('Настройка этого сервиса ещё не завершена.', style: s.body(15)),
          if (client['details'] case final String details when details != 'Подключение проходит проверку')
            Text(details, style: s.body(15)),
          if (eligible && address != null && !reconnect) ..._manualSetup(context, id, address, showHeading: true),
          if (eligible && url != null)
            TextButton(onPressed: () => _openLink(url), child: Text(grant != null ? 'Открыть ИИ' : 'Подключить')),
          if (grant != null) ...[
            if (grant['last_used'] != null) Text('Последнее обращение: ${date(grant['last_used'])}'),
            for (final scope in (grant['scopes'] as String).split(' '))
              if (scope.endsWith('.write'))
                TextButton(
                  onPressed: _busy == null ? () => _revoke(id, scope) : null,
                  child: Text('Отключить: ${rights[scope]}'),
                )
              else
                Text(rights[scope] ?? scope),
            TextButton(onPressed: _busy == null ? () => _revoke(id) : null, child: const Text('Отозвать подключение')),
          ],
          if (eligible && address != null && reconnect)
            ExpansionTile(
              key: const PageStorageKey('my-ai:chatgpt-reconnect'),
              tilePadding: EdgeInsets.zero,
              shape: const Border(),
              collapsedShape: const Border(),
              expandedCrossAxisAlignment: CrossAxisAlignment.start,
              title: Text('Как подключить ещё раз', style: s.body(15, weight: FontWeight.w600)),
              children: _manualSetup(context, id, address, showHeading: false),
            ),
        ],
      ),
    );
  }

  List<Widget> _manualSetup(BuildContext context, String id, String address, {required bool showHeading}) => [
    if (id == 'chatgpt') ...[
      if (showHeading) ...[
        Text('Как подключить в веб-версии ChatGPT', style: AppStyle.of(context).name(16)),
        const SizedBox(height: Space.s),
      ],
      const Text(
        '1. Открой плагины ChatGPT в браузере. Нажми «Добавить» и выбери '
        '«Добавить пользовательский сервер MCP».',
      ),
      TextButton(
        onPressed: () => _openLink('https://chatgpt.com/plugins'),
        child: const Text('Открыть плагины ChatGPT'),
      ),
      const Text('2. Скопируй адрес ниже. Назови плагин «Капибара», вставь адрес, выбери OAuth и создай плагин.'),
    ] else ...[
      const Text('В настройках удалённого MCP укажи адрес сервера.'),
      Text('Если сервис запрашивает Client ID, введи $id.'),
    ],
    SelectableText(address, key: PageStorageKey('my-ai-address:$id')),
    TextButton(
      onPressed: () async {
        await Clipboard.setData(ClipboardData(text: address));
        if (context.mounted) showToast(context, 'Адрес скопирован');
      },
      child: const Text('Скопировать адрес'),
    ),
    if (id == 'chatgpt') ...[
      const Text('3. Когда ChatGPT попросит подключиться, войди в Капибару и выбери, что ему разрешить.'),
      TextButton(
        onPressed: () =>
            _openLink('https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt'),
        child: const Text('Справка OpenAI'),
      ),
    ],
  ];
}
