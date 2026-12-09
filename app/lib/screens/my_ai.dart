import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:url_launcher/url_launcher.dart';

import '../api/api.dart';
import '../theme/app_theme.dart';
import '../theme/tokens.dart';
import '../widgets/common.dart';
import 'files.dart' show BackRow;

class MyAiScreen extends StatefulWidget {
  static const title = 'Подключение AI-агента';
  static const entryTitle = 'Подключить AI-агента';

  static bool _claudeReady(Map? client, String? mcpUrl) => client?['manual_ready'] == true && mcpUrl != null;

  static String? _address(dynamic value) => value is String && value.trim().isNotEmpty ? value : null;

  final Api api;
  const MyAiScreen({super.key, required this.api});

  @override
  State<MyAiScreen> createState() => _MyAiScreenState();
}

class _MyAiScreenState extends State<MyAiScreen> with WidgetsBindingObserver {
  late Future<dynamic> _data;
  String? _busy;
  // ChatGPT исключает такие ссылки из Universal Links на iOS.
  static const _chatGptPluginsUrl = 'https://chatgpt.com/plugins?no_universal_links=1';
  // Claude исключает из Universal Links ссылки с этим фрагментом.
  static const _claudeSettingsUrl = 'https://claude.ai/customize/connectors#no_universal_links';
  static const selectableClients = ['chatgpt', 'claude'];
  static const clientNames = {
    'chatgpt': 'ChatGPT',
    'claude': 'Claude',
    'gemini': 'Gemini',
    'qwen': 'Qwen',
    'kimi': 'Kimi',
  };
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
    final clients = {for (final client in data['clients'] as List) client['id'] as String: client as Map};
    final grants = {for (final grant in data['connections'] as List) grant['client'] as String: grant as Map};
    final otherGrants = grants.keys.where((id) => !selectableClients.contains(id)).toList();
    final eligible = data['eligible'] == true;
    final mcpUrl = MyAiScreen._address(data['mcp_url']);
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: Space.l),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Text(
            'Подключи свой ИИ, чтобы спрашивать о расписании, дедлайнах и баллах. '
            'Ты выбираешь, что ему доступно.',
            style: s.body(16),
          ),
          const SizedBox(height: Space.s),
          Text(
            'По умолчанию отмечено только чтение этих данных. '
            'Чтение файлов и сдачу работ выбираешь отдельно. '
            'Сдача доступна, если её включили для сервиса.',
            style: s.body(14),
          ),
          const SizedBox(height: Space.m),
          Text('Аккаунт: ${data['account']}', style: s.body(15, color: s.p.muted)),
          if (!eligible) const Text('Подключение сейчас недоступно.'),
          if (data['promo_end'] != null && data['promo_end'] * 1000 > DateTime.now().millisecondsSinceEpoch)
            Text('Общий период доступа до ${date(data['promo_end'])}'),
          for (final id in selectableClients) ...[
            const SizedBox(height: Space.m),
            _clientTile(context, id, clients[id], grants[id], eligible: eligible, mcpUrl: mcpUrl),
          ],
          const SizedBox(height: Space.m),
          Text('Тестируем доступ к другим моделям', style: s.body(15, color: s.p.muted)),
          if (otherGrants.isNotEmpty) ...[
            const Section('Выданный доступ'),
            for (final id in otherGrants) ...[
              _clientTile(context, id, clients[id], grants[id]),
              const SizedBox(height: Space.m),
            ],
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

  Widget _clientTile(BuildContext context, String id, Map? client, Map? grant, {bool eligible = false, String? mcpUrl}) {
    final s = AppStyle.of(context);
    final isChatGpt = id == 'chatgpt';
    final claudeSetup = id == 'claude' && eligible && grant == null && MyAiScreen._claudeReady(client, mcpUrl);
    final url = isChatGpt ? MyAiScreen._address(client?['url']) : null;
    final address = isChatGpt && client?['manual'] == true ? mcpUrl : null;
    final configured = address != null || url != null || claudeSetup;
    final title = Text(client?['name'] ?? clientNames[id] ?? id, style: s.name(18));
    if (!isChatGpt && !claudeSetup && grant == null) {
      return Tile(
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [title, Text('Проверяем подключение', style: s.body(15, color: s.p.muted))],
        ),
      );
    }
    final status = isChatGpt && !eligible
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
        title: title,
        subtitle: Text(status, style: s.body(15, color: s.p.muted)),
        iconColor: s.p.muted,
        collapsedIconColor: s.p.muted,
        expandedCrossAxisAlignment: CrossAxisAlignment.start,
        children: [
          if (isChatGpt) ...[
            if (!eligible)
              Text('Подключение ещё не открыто для этого аккаунта.', style: s.body(15))
            else if (!configured && grant == null)
              Text('Настройка этого сервиса ещё не завершена.', style: s.body(15)),
            if (client?['details'] case final String details when details != 'Подключение проходит проверку')
              Text(details, style: s.body(15)),
          ],
          if (eligible && address != null && grant == null) ..._chatGptManualSetup(context, address, showHeading: true),
          if (claudeSetup) ..._claudeManualSetup(context, mcpUrl!),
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
          if (eligible && address != null && grant != null)
            ExpansionTile(
              key: const PageStorageKey('my-ai:chatgpt-reconnect'),
              tilePadding: EdgeInsets.zero,
              shape: const Border(),
              collapsedShape: const Border(),
              expandedCrossAxisAlignment: CrossAxisAlignment.start,
              title: Text('Как подключить ещё раз', style: s.body(15, weight: FontWeight.w600)),
              children: _chatGptManualSetup(context, address, showHeading: false),
            ),
        ],
      ),
    );
  }

  Future<void> _copy(BuildContext context, String value, String message) async {
    try {
      await Clipboard.setData(ClipboardData(text: value));
    } catch (error) {
      if (error is! PlatformException && error is! MissingPluginException) rethrow;
      if (context.mounted) {
        showToast(context, 'Не удалось скопировать. Выдели значение и скопируй вручную.', kind: ToastKind.error);
      }
      return;
    }
    if (context.mounted) showToast(context, message);
  }

  List<Widget> _claudeManualSetup(BuildContext context, String address) => [
    const Text(
      '1. Открой настройки в веб-версии Claude. Нажми Add, выбери свой веб-коннектор и назови его «Капибара».',
    ),
    TextButton(
      onPressed: () => _openLink(_claudeSettingsUrl),
      child: const Text('Открыть настройки Claude'),
    ),
    const SelectableText(_claudeSettingsUrl, key: PageStorageKey('my-ai-settings-url:claude')),
    TextButton(
      onPressed: () => _copy(context, _claudeSettingsUrl, 'Ссылка на настройки Claude скопирована'),
      child: const Text('Скопировать ссылку на настройки Claude'),
    ),
    const Text(
      '2. Вставь адрес MCP. В OAuth client выбери Use your own OAuth client. '
      'Введи Client ID, а Client Secret оставь пустым.',
    ),
    SelectableText(address, key: const PageStorageKey('my-ai-address:claude')),
    TextButton(
      onPressed: () => _copy(context, address, 'Адрес скопирован'),
      child: const Text('Скопировать адрес'),
    ),
    const SelectableText('claude', key: PageStorageKey('my-ai-client-id:claude')),
    TextButton(
      onPressed: () => _copy(context, 'claude', 'Client ID скопирован'),
      child: const Text('Скопировать Client ID'),
    ),
    const Text('3. Нажми Add, затем Connect. В Капибаре подтверди нужные права.'),
  ];

  List<Widget> _chatGptManualSetup(BuildContext context, String address, {required bool showHeading}) => [
    if (showHeading) ...[
      Text('Как подключить в веб-версии ChatGPT', style: AppStyle.of(context).name(16)),
      const SizedBox(height: Space.s),
    ],
    const Text(
      '1. Открой плагины в веб-версии ChatGPT. Нажми «Добавить» и выбери '
      '«Добавить пользовательский сервер MCP».',
    ),
    TextButton(
      onPressed: () => _openLink(_chatGptPluginsUrl),
      child: const Text('Открыть плагины ChatGPT'),
    ),
    const SelectableText(_chatGptPluginsUrl, key: PageStorageKey('my-ai-plugins-url:chatgpt')),
    TextButton(
      onPressed: () => _copy(context, _chatGptPluginsUrl, 'Ссылка на плагины скопирована'),
      child: const Text('Скопировать ссылку на плагины'),
    ),
    const Text('2. Скопируй адрес ниже. Назови плагин «Капибара», вставь адрес, выбери OAuth и создай плагин.'),
    SelectableText(address, key: const PageStorageKey('my-ai-address:chatgpt')),
    TextButton(
      onPressed: () => _copy(context, address, 'Адрес скопирован'),
      child: const Text('Скопировать адрес'),
    ),
    const Text('3. Когда ChatGPT попросит подключиться, войди в Капибару и выбери, что ему разрешить.'),
    TextButton(
      onPressed: () =>
          _openLink('https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt'),
      child: const Text('Справка OpenAI'),
    ),
  ];
}
