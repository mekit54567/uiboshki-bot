/// Учебный календарь совпадает с сервером (Москва, UTC+3).
/// Для пар, таймеров и виджетов оставляем исходный момент. Календарные
/// поля храним в UTC, чтобы смена пояса и летнее время телефона их не меняли.
const _moscow = Duration(hours: 3);

DateTime campusTime(DateTime instant) => instant.toUtc().add(_moscow);

/// Календарные поля без пояса, например из формы или стенда.
DateTime calendarFields(DateTime d) =>
    DateTime.utc(d.year, d.month, d.day, d.hour, d.minute, d.second, d.millisecond, d.microsecond);

DateTime campusInstant(DateTime fields) => calendarFields(fields).subtract(_moscow);

DateTime? mskAt(String date, String hm) => hm.isEmpty ? null : DateTime.tryParse('${date}T$hm:00+03:00');

String _two(int n) => n.toString().padLeft(2, '0');
String _hm(DateTime d) => '${_two(d.hour)}:${_two(d.minute)}';
String _date(DateTime d) => '${_two(d.day)}.${_two(d.month)}';
String mskHm(DateTime t) => _hm(campusTime(t));

/// Местное время имеет смысл только вне московского пояса. При переходе
/// через полночь явно указываем, к какому дню относится начало и конец.
String localCampusTime(DateTime? start, {DateTime? end, Duration? offset}) {
  if (start == null) return '';
  DateTime local(DateTime t) => offset == null ? t.toLocal() : t.toUtc().add(offset);
  final a = local(start);
  final b = end == null ? null : local(end);
  if ((offset ?? a.timeZoneOffset) == _moscow && (b == null || (offset ?? b.timeZoneOffset) == _moscow)) return '';
  final date = _date(a) == _date(campusTime(start)) ? '' : '${_date(a)} ';
  final until = b == null ? '' : '–${_date(a) == _date(b) ? '' : '${_date(b)} '}${_hm(b)}';
  return '$date${_hm(a)}$until';
}

String campusSuffix(DateTime t) {
  final local = localCampusTime(t);
  return local.isEmpty ? '' : ' МСК · $local местное';
}

String campusClocks(DateTime t) {
  final local = localCampusTime(t);
  if (local.isEmpty) return '';
  final m = campusTime(t);
  return 'Расписание по Москве\n${_date(m)} ${_hm(m)} МСК · $local местное';
}
