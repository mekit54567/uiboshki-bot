# Подготовка Капибары к ручному выпуску в RuStore

`tools/rustore_stage.py` отправляет одну релизную APK пакета `ru.uiboshki.app` на модерацию. В консоли после одобрения остаётся ручная публикация. Подтверждение готовности к публикации - состояние `READY_FOR_PUBLICATION`.

## Входные данные

- Приватный каталог CI для журнала, который сохраняется при повторных запусках. Один запуск на пакет, без параллельной правки его черновиков в консоли. RuStore предупреждает, что создание нового черновика может удалить прежний. Скрипт сериализует запуски на одном сервере по пакету и системному пользователю. На время создания черновика исключи другие запуски и правки в консоли. [Создание черновика](https://www.rustore.ru/help/work-with-rustore-api/api-upload-publication-app/create-draft-version)
- `RUSTORE_API_KEY_ID` и `RUSTORE_API_PRIVATE_KEY_B64` из секретов защищённого окружения. Ключу нужны доступ к пакету и методы просмотра приложений, списка и деталей версий, создания черновика, загрузки APK и отправки на модерацию. Ключ настраивает владелец или администратор в RuStore Console. [Доступ и ключи](https://www.rustore.ru/help/work-with-rustore-api/api-authorization-process) · [Подпись для входа](https://www.rustore.ru/help/work-with-rustore-api/api-authorization-token)
- Python 3.11+, `httpx`, `cryptography`, Android SDK `aapt2` и `apksigner` в `PATH` либо их пути в аргументах. Для `--signer-sha256` берите отпечаток ключа ранее опубликованной версии из доверенного источника, например RuStore Console. Версию и `versionCode` сверяйте с утверждённой подписанной сборкой, а `--ready-sha` - с фактически выложенным полным серверным SHA. Скрипт проверяет публичный `/ready` перед каждым действием в RuStore, которое меняет состояние версии.

## Запуск после приёмки боевой выкладки

```sh
python3 tools/rustore_stage.py --journal "$RUSTORE_JOURNAL" stage \
  --ready-sha "$VERIFIED_DEPLOY_SHA" --apk "$APPROVED_APK" \
  --apk-sha256 "$APPROVED_APK_SHA256" --allow-create \
  --version "$APPROVED_VERSION" --version-code "$APPROVED_VERSION_CODE" \
  --signer-sha256 "$TRUSTED_ANDROID_CERT_SHA256" --notes "$RUSTORE_NOTES"

python3 tools/rustore_stage.py --journal "$RUSTORE_JOURNAL" status --wait-seconds 300
```

Указывай `--allow-create` для первого запуска в согласованное окно. `--apk-sha256` берётся из утверждённого артефакта CI.

При необходимости `--moderator-note` принимает путь к подготовленной заметке для модератора до 180 знаков. Передавайте содержимое с тестовыми данными только через защищённый файл, отдельно от журналов CI. По умолчанию поля карточки берутся из действующей версии. Если API требует новые декларации или данные для модерации, он остановится на черновике. Дальше можно заполнить данные в консоли после сверки версии. [Загрузка APK](https://www.rustore.ru/help/work-with-rustore-api/api-upload-publication-app/apk-file-upload/file-upload-apk) · [Разрешения и декларации](https://www.rustore.ru/help/work-with-rustore-api/api-upload-publication-app/apk-file-upload)

Журнал сохраняется до каждой операции. При неоднозначном ответе скрипт повторно читает известный ID и может продолжить только при положительном подтверждении результата. Сверка APK использует `versionCode`, имя версии, размер и имя файла с SHA-256 локального APK. API не возвращает SHA-256 удалённого APK. При неподтверждённом создании черновика надо сверить его в консоли. [Сведения о версии](https://www.rustore.ru/help/work-with-rustore-api/api-upload-publication-app/app-version-detail) · [Отправка на модерацию](https://www.rustore.ru/help/work-with-rustore-api/api-upload-publication-app/send-draft-app-for-moderation) · [Статусы](https://www.rustore.ru/help/work-with-rustore-api/api-upload-publication-app/get-version-status)

## Локальная проверка

```sh
python3 -m pytest -q tests/test_rustore_stage.py
```

Тесты используют `httpx.MockTransport`, временный RSA-ключ и имитацию Android SDK. Реальные APK, данные магазина и приватные ключи в тестах не используются.
