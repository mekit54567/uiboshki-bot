# Room загружает WorkDatabase_Impl через reflection при старте WorkManager.
# R8 в AGP 9 может оптимизировать эти классы и сломать запуск release APK.
-keep class androidx.work.impl.WorkDatabase { *; }
-keep class androidx.work.impl.WorkDatabase_Impl { *; }
