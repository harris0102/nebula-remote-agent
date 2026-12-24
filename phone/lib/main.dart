/// Nebula — voice control for your computer, from your phone.
library;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import 'ui/home.dart';
import 'ui/theme.dart';

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  // Edge-to-edge with transparent system bars: the cosmic background runs behind the
  // status and navigation bars rather than stopping at a grey strip, which is what makes
  // it read as a background rather than a panel.
  SystemChrome.setEnabledSystemUIMode(SystemUiMode.edgeToEdge);
  SystemChrome.setSystemUIOverlayStyle(const SystemUiOverlayStyle(
    statusBarColor: Colors.transparent,
    systemNavigationBarColor: Colors.transparent,
    statusBarIconBrightness: Brightness.light,
    systemNavigationBarIconBrightness: Brightness.light,
  ));
  runApp(const NebulaApp());
}

class NebulaApp extends StatelessWidget {
  const NebulaApp({super.key});

  @override
  Widget build(BuildContext context) {
    // One theme, not a light/dark pair: Nebula is a dark product by design, and a light
    // variant would fight the starfield rather than complement it.
    final theme = buildNebulaTheme();
    return MaterialApp(
      title: appName,
      theme: theme,
      darkTheme: theme,
      themeMode: ThemeMode.dark,
      debugShowCheckedModeBanner: false,
      home: const HomePage(),
    );
  }
}
