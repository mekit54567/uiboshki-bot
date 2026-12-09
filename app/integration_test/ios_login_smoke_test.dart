// iOS simulator pilot: the real login UI, with synthetic in-memory API only.
// No credentials, real accounts, external links or server writes.
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:integration_test/integration_test.dart';
import 'package:uiboshki/api/api.dart';
import 'package:uiboshki/screens/login.dart';
import 'package:uiboshki/theme/app_theme.dart';

void main() {
  final binding = IntegrationTestWidgetsFlutterBinding.ensureInitialized();

  testWidgets('review login opens its input on iOS', (tester) async {
    final requests = <String>[];
    final client = MockClient((request) async {
      final key = '${request.method} ${request.url.path}';
      requests.add(key);
      if (key == 'GET /api/v1/auth/providers') {
        return http.Response(
          jsonEncode({'items': [], 'code': true}),
          200,
          headers: {'content-type': 'application/json'},
        );
      }
      throw StateError('Unexpected request in offline pilot: $key');
    });
    final api = Api(client: client);
    await tester.pumpWidget(
      AppStyle(
        p: Palette.depth,
        font: FontChoice.book,
        child: MaterialApp(
          home: LoginScreen(api: api, onDone: () {}),
        ),
      ),
    );
    await tester.pumpAndSettle(const Duration(milliseconds: 100));
    expect(requests, contains('GET /api/v1/auth/providers'));
    expect(find.byKey(const Key('login-code')), findsOneWidget);
    await binding.takeScreenshot('01_login');
    await tester.tap(find.byKey(const Key('login-code')));
    await tester.pumpAndSettle(const Duration(milliseconds: 100));
    expect(find.byType(TextField), findsOneWidget);
    await binding.takeScreenshot('02_code_form');
  });
}
