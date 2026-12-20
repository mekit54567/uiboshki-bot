import 'dart:io';
import 'package:integration_test/integration_test_driver_extended.dart';

Future<void> main() async {
  await Directory('ios-pilot-artifacts').create(recursive: true);
  await integrationDriver(
    onScreenshot: (name, bytes, [args]) async {
      if (bytes.isEmpty || !RegExp(r'^[a-zA-Z0-9_-]+$').hasMatch(name)) {
        return false;
      }
      await File('ios-pilot-artifacts/$name.png').writeAsBytes(bytes);
      return true;
    },
  );
}
