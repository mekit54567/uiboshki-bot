import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:url_launcher/url_launcher.dart';

import '../api/api.dart';
import '../api/models.dart' show monthsGen;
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

  String _publicAccessDeadline(int seconds) {
    final moscowTime = DateTime.fromMillisecondsSinceEpoch(seconds * 1000, isUtc: true).add(const Duration(hours: 3));
    final hours = moscowTime.hour.toString().padLeft(2, '0');
    final minutes = moscowTime.minute.toString().padLeft(2, '0');
    return 'Общий доступ до ${moscowTime.day} ${monthsGen[moscowTime.month - 1]} ${moscowTime.year} г. '
        'в $hours:$minutes МСК.';
  }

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
    final promoEnd = data['promo_end'];
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: Space.l),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Text(
            'Подключи свой ИИ, чтобы спрашивать про расписание, дедлайны и баллы.',
            style: s.body(16),
          ),
          const SizedBox(height: Space.s),
          Text(
            'При подключении уже отмечено чтение этих данных. '
            'Файлы разрешаешь отдельно. '
            'Сдачу работ можно разрешить, если её включили для сервиса.',
            style: s.body(14),
          ),
          const SizedBox(height: Space.m),
          Text('Аккаунт: ${data['account']}', style: s.body(13, color: s.p.muted)),
          if (!eligible)
            Text('Для этого аккаунта подключение пока недоступно.', style: s.body(14)),
          if (promoEnd is int && promoEnd * 1000 > DateTime.now().millisecondsSinceEpoch) ...[
            const SizedBox(height: Space.xs),
            Text(_publicAccessDeadline(promoEnd), style: s.body(14, color: s.p.muted)),
          ],
          for (final id in selectableClients) ...[
            const SizedBox(height: Space.m),
            _clientTile(context, id, clients[id], grants[id], eligible: eligible, mcpUrl: mcpUrl),
          ],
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
    final details = isChatGpt ? MyAiScreen._address(client?['details']) : null;
    final note = details != null && details != 'Подключение проходит проверку'
        ? Text(details, style: s.body(14))
        : null;
    final status = grant != null
        ? 'Подключено'
        : !eligible
        ? 'Доступ пока закрыт'
        : configured
        ? 'Можно подключить'
        : isChatGpt
        ? 'Подключение готовится'
        : 'Проверяем подключение';
    final subtitle = Text(status, style: s.body(15, color: s.p.muted));
    if (grant == null && !(eligible && configured)) {
      return Tile(
        key: PageStorageKey('my-ai:$id'),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [title, subtitle, ?note],
        ),
      );
    }
    return Tile(
      padding: EdgeInsets.zero,
      child: ExpansionTile(
        key: PageStorageKey('my-ai:$id'),
        tilePadding: const EdgeInsets.symmetric(horizontal: Space.l, vertical: Space.xs),
        childrenPadding: const EdgeInsets.fromLTRB(Space.l, 0, Space.l, Space.l),
        shape: const Border(),
        collapsedShape: const Border(),
        title: title,
        subtitle: subtitle,
        iconColor: s.p.muted,
        collapsedIconColor: s.p.muted,
        expandedCrossAxisAlignment: CrossAxisAlignment.start,
        children: [
          ?note,
          if (eligible && address != null && grant == null) ..._chatGptManualSetup(context, address),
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
              children: [
                Text(
                  'В новом чате того же аккаунта ChatGPT выбери уже подключённый плагин. '
                  'Повторное подключение заменит предыдущий доступ ChatGPT к Капибаре.',
                  style: s.body(14),
                ),
                ..._chatGptManualSetup(context, address),
              ],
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

  Widget _setupHeading(BuildContext context, String text) => Padding(
    padding: const EdgeInsets.only(top: Space.m, bottom: Space.s),
    child: Semantics(
      header: true,
      child: Text(text, style: AppStyle.of(context).name(14)),
    ),
  );

  Widget _openInBrowser(BuildContext context, String url, String label) {
    final style = AppStyle.of(context);
    return SizedBox(
      width: double.infinity,
      child: FilledButton(
        style: FilledButton.styleFrom(
          backgroundColor: style.p.accent,
          foregroundColor: style.p.onAccent,
          shape: const StadiumBorder(),
          minimumSize: const Size(0, 48),
          padding: const EdgeInsets.symmetric(
            horizontal: Space.l,
            vertical: Space.m,
          ),
        ),
        onPressed: () => _openLink(url),
        child: Text(
          label,
          textAlign: TextAlign.center,
          style: style.body(14, color: style.p.onAccent),
        ),
      ),
    );
  }

  Widget _setupValue(
    BuildContext context, {
    required String label,
    required String value,
    required Key valueKey,
    required String copyLabel,
    required String success,
  }) {
    final style = AppStyle.of(context);
    return Padding(
      padding: const EdgeInsets.only(top: Space.s),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Container(
            width: double.infinity,
            padding: const EdgeInsets.all(Space.m),
            decoration: BoxDecoration(
              color: style.p.bg,
              borderRadius: BorderRadius.circular(Radii.chip),
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(label, style: style.body(13, color: style.p.muted)),
                const SizedBox(height: Space.xs),
                SelectableText(value, key: valueKey, style: style.body(13)),
              ],
            ),
          ),
          TextButton(
            onPressed: () => _copy(context, value, success),
            child: Text(copyLabel),
          ),
        ],
      ),
    );
  }

  List<Widget> _claudeManualSetup(BuildContext context, String address) {
    final body = AppStyle.of(context).body(14);
    return [
      _setupHeading(context, '1. Настройки в браузере'),
      _openInBrowser(context, _claudeSettingsUrl, 'Открыть настройки Claude'),
      _setupValue(
        context,
        label: 'Ссылка на настройки',
        value: _claudeSettingsUrl,
        valueKey: const PageStorageKey('my-ai-settings-url:claude'),
        copyLabel: 'Скопировать ссылку',
        success: 'Ссылка на настройки Claude скопирована',
      ),
      _setupHeading(context, '2. Добавь Капибару'),
      Text(
        'Нажми Add → Custom → Web (или Add custom connector). '
        'Укажи имя «Капибара» и адрес MCP, затем продолжи с OAuth. '
        'В OAuth client выбери Automatic registration (DCR). Если регистрация не проходит, '
        'выбери Use your own OAuth client и введи Client ID. Client Secret оставь пустым.',
        style: body,
      ),
      _setupValue(
        context,
        label: 'Адрес MCP',
        value: address,
        valueKey: const PageStorageKey('my-ai-address:claude'),
        copyLabel: 'Скопировать адрес',
        success: 'Адрес скопирован',
      ),
      _setupValue(
        context,
        label: 'Client ID',
        value: 'claude',
        valueKey: const PageStorageKey('my-ai-client-id:claude'),
        copyLabel: 'Скопировать Client ID',
        success: 'Client ID скопирован',
      ),
      _setupHeading(context, '3. Разреши доступ'),
      Text(
        'Нажми Add, затем Connect. В Капибаре выбери, что разрешить Claude.',
        style: body,
      ),
    ];
  }

  List<Widget> _chatGptManualSetup(BuildContext context, String address) {
    final style = AppStyle.of(context);
    final body = style.body(14);
    return [
      _setupHeading(context, '1. Настройки в браузере'),
      _openInBrowser(context, _chatGptPluginsUrl, 'Открыть плагины ChatGPT'),
      _setupHeading(context, '2. Добавь Капибару'),
      Text(
        'Нажми «Добавить» → «Добавить пользовательский сервер MCP». '
        'Назови плагин «Капибара». Вставь адрес ниже в поле «URL-адрес сервера» '
        'и выбери OAuth в поле «Аутентификация».',
        style: body,
      ),
      _setupValue(
        context,
        label: 'URL-адрес сервера MCP',
        value: address,
        valueKey: const PageStorageKey('my-ai-address:chatgpt'),
        copyLabel: 'Скопировать адрес MCP',
        success: 'Адрес скопирован',
      ),
      _setupHeading(context, '3. Разреши доступ'),
      Text(
        'Подтверди предупреждение и нажми «Создать как плагин». '
        'Войди в Капибару и выбери, что разрешить ChatGPT.',
        style: body,
      ),
      TextButton(
        onPressed: () => _openLink(
          'https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt',
        ),
        child: const Text('Справка OpenAI'),
      ),
      ExpansionTile(
        key: const PageStorageKey('my-ai:chatgpt-browser-fallback'),
        tilePadding: EdgeInsets.zero,
        shape: const Border(),
        collapsedShape: const Border(),
        expandedCrossAxisAlignment: CrossAxisAlignment.start,
        title: Text('Если открылось приложение', style: style.body(15, weight: FontWeight.w600)),
        children: [
          Text('Открой Safari или другой браузер и вставь эту ссылку в адресную строку.', style: body),
          _setupValue(
            context,
            label: 'Ссылка для браузера',
            value: _chatGptPluginsUrl,
            valueKey: const PageStorageKey('my-ai-plugins-url:chatgpt'),
            copyLabel: 'Скопировать ссылку для браузера',
            success: 'Ссылка на плагины скопирована',
          ),
        ],
      ),
    ];
  }
}
