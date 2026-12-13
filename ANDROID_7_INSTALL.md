# Установка Telegram-бота ЧЛХЛ на Android 7.0

Инструкция для версии бота из папки `codex-chlhl_game_bot`.
Составлена 13 декабря 2026 года по результатам установки в Termux:
пользователь подтвердил успешный запуск бота.

На телефоне использовались Python 3.14.10 и сборка `uv 0.13.14`
для `armv7-linux-androideabi`. Проект требует Python 3.12 или новее.
Установка через `uv sync` остановилась на ограничениях создания жёстких
ссылок. Рабочий путь — установка через `pip` в окружение `.venv`, затем
запуск Python из этого окружения.

## 1. Подготовка Termux

Установите Termux с [F-Droid](https://f-droid.org/packages/com.termux/).
Все следующие команды выполняются внутри Termux на телефоне.

Обновите пакеты и установите инструменты:

```bash
pkg update
pkg upgrade
pkg install python python-pip git openssh nano clang make pkg-config libxml2 libxslt rust
```

- `libxml2` и `libxslt` нужны для сборки `lxml`.
- `clang`, `make` и `pkg-config` нужны для сборки нативных зависимостей.
- Rust нужен для сборки `pydantic-core`, который используется через `aiogram`.

Установка инструментов и сборка пакетов на телефоне могут занять время.

## 2. Копирование проекта

Храните проект в домашней папке Termux. В описанной установке путь был таким:

```text
/data/data/com.termux/files/home/prjs/chlhl_games_bot/codex-chlhl_game_bot
```

Если репозиторий ещё не скопирован, замените `URL_РЕПОЗИТОРИЯ` настоящим
HTTPS- или SSH-адресом и выполните:

```bash
mkdir -p ~/prjs
cd ~/prjs
git clone URL_РЕПОЗИТОРИЯ chlhl_games_bot
```

Если репозиторий уже есть на телефоне, повторно клонировать его не нужно.
Перейдите в папку нужной версии бота:

```bash
cd ~/prjs/chlhl_games_bot/codex-chlhl_game_bot
ls pyproject.toml
```

Если проект лежит в другом месте, используйте свой путь. В этой версии
зависимости перечислены в `pyproject.toml`; файл `requirements.txt` не нужен.

## 3. Виртуальное окружение

Если `.venv` уже создано предыдущей командой `uv sync`, используйте его.
Для новой установки создайте окружение без встроенного `pip`:

```bash
python -m venv --without-pip .venv
```

Далее системный `pip` из пакета Termux `python-pip` будет устанавливать
зависимости в `.venv` через параметр `--python .venv`.
Активировать окружение командой `source` не требуется.

## 4. Уровень Android API и установка зависимостей

Перед сборкой укажите уровень Android API:

```bash
export ANDROID_API_LEVEL="$(getprop ro.build.version.sdk)"
echo "$ANDROID_API_LEVEL"
```

Для Android 7.0 ожидается `24`. Используйте значение, полученное с телефона.
Если команда ничего не вывела, сначала выясните причину — сборщик требует
числовое значение. Переменная действует в текущей сессии Termux; в новой
сессии перед повторной сборкой выполните `export` ещё раз.

Установите проект со всеми зависимостями и пакет данных часовых поясов:

```bash
python -m pip --python .venv install .
python -m pip --python .venv install tzdata
```

`tzdata` нужен, чтобы планировщик нашёл часовой пояс `Asia/Yekaterinburg`.
На момент составления инструкции этот пакет не указан напрямую в
`pyproject.toml`, поэтому устанавливается отдельно.

Этот способ читает зависимости из `pyproject.toml`, но не использует
закреплённые версии из `uv.lock`. Поэтому версии пакетов могут отличаться
от установленных через `uv sync` и меняться при новой установке.

## 5. Токен бота

Если `.env` уже настроен, сохраните существующий файл. Для новой установки:

```bash
cp -n .env.example .env
nano .env
```

Укажите токен, полученный у [@BotFather](https://t.me/BotFather):

```dotenv
BOT_TOKEN=ВАШ_ТОКЕН_БОТА
```

В `nano`: `Ctrl+O`, Enter — сохранить; `Ctrl+X` — выйти.
Не публикуйте токен и не добавляйте `.env` в Git.

## 6. Запуск и проверка

Из папки `codex-chlhl_game_bot` запустите:

```bash
.venv/bin/python -m chlhl_bot
```

Откройте бота в Telegram и отправьте `/start`. Проверьте, что появляется
меню и бот отвечает на команды. Остановить процесс можно через `Ctrl+C`.

Не запускайте одновременно два экземпляра бота с одним токеном:
получение обновлений через polling будет конфликтовать.

После установки через `pip` используйте прямой запуск выше.
`uv run` может снова начать синхронизацию и столкнуться с ошибками блокировок.

## 7. Работа в фоне и повторный запуск

В настройках Android отключите ограничения батареи для Termux.
Перед запуском бота можно удерживать устройство от сна:

```bash
termux-wake-lock
```

Оставьте сессию с ботом работающей. Это не гарантирует, что Android никогда
не завершит процесс; боту также постоянно нужен интернет.
После остановки бота, если удержание от сна больше не нужно:

```bash
termux-wake-unlock
```

После перезагрузки телефона откройте Termux и запустите заново:

```bash
cd ~/prjs/chlhl_games_bot/codex-chlhl_game_bot
termux-wake-lock
.venv/bin/python -m chlhl_bot
```

Устанавливать зависимости при каждом запуске не требуется.
Эта инструкция не настраивает автоматический запуск после перезагрузки.

## Ошибки, встретившиеся при установке

### SSH: `Permission denied (publickey)`

GitHub не принял SSH-ключ. Проверьте, что публичный ключ добавлен в
GitHub → Settings → SSH and GPG keys. Если ключ называется `github`:

```bash
cat ~/.ssh/github.pub
ssh -i ~/.ssh/github -o IdentitiesOnly=yes -T git@github.com
```

В GitHub добавляется только содержимое `github.pub`. Файл `github` без
расширения — закрытый ключ; его нельзя передавать другим людям.

При попытке `ssh-add github` также встречалась ошибка
`Could not open a connection to your authentication agent`, а при запуске
агента — отсутствие каталога `~/.ssh/agent`. Каталог можно подготовить так:

```bash
mkdir -p ~/.ssh/agent
chmod 700 ~/.ssh ~/.ssh/agent
eval "$(ssh-agent -s)"
ssh-add ~/.ssh/github
```

Если агент снова не запустился, сначала разберите его сообщение об ошибке.
Проверка через `ssh -i` выше не требует агента. Завершение настройки SSH
по переписке отдельно не подтверждалось.

### `uv`: `Could not acquire lock` / `Permission denied`

Изначальная команда:

```bash
uv sync --python "$(command -v python)"
```

завершалась ошибкой сохранения временного файла в кэше. Смена кэша на
`~/uv-cache` не помогла, хотя обычные `touch` и `mv` работали, а папки
принадлежали пользователю Termux.

Диагностика через `strace`:

```bash
pkg install strace
UV_CACHE_DIR="$HOME/uv-cache" strace -f -e trace=%file \
  -o "$HOME/uv-trace.log" \
  uv sync --python "$(command -v python)"
grep -E 'EACCES|EPERM' "$HOME/uv-trace.log" | tail -20
```

показала отказ `EACCES` при `linkat`: создании жёсткой ссылки из временного
файла в `~/uv-cache/.lock`.

Создание файла заранее помогло пройти этот этап:

```bash
touch "$HOME/uv-cache/.lock"
UV_CACHE_DIR="$HOME/uv-cache" uv sync \
  --python "$(command -v python)" \
  --link-mode copy
```

Но затем аналогичные ошибки возникли в отдельных каталогах сборки проекта
и `lxml`. Параметр `--link-mode copy` не устранил создание жёстких ссылок
для блокировок. Поэтому итоговая установка выполнена через `pip` в `.venv`,
как описано выше. Изменение обычных прав доступа не решало найденную причину.

### `lxml`: не найдены `libxml2` и `libxslt`

Сообщение:

```text
Please make sure the libxml2 and libxslt development packages are installed.
```

Решение — установить библиотеки и инструменты сборки:

```bash
pkg install clang make pkg-config libxml2 libxslt
python -m pip --python .venv install .
```

### `pydantic-core`: не определён Android API

Сообщение от `maturin`:

```text
Failed to determine Android API level.
Please set the ANDROID_API_LEVEL environment variable.
```

Решение в том же окне Termux:

```bash
export ANDROID_API_LEVEL="$(getprop ro.build.version.sdk)"
python -m pip --python .venv install .
```

### При запуске не найден часовой пояс

Сообщения:

```text
ModuleNotFoundError: No module named 'tzdata'
ZoneInfoNotFoundError: 'No time zone found with key Asia/Yekaterinburg'
```

Решение:

```bash
python -m pip --python .venv install tzdata
.venv/bin/python -m chlhl_bot
```

После этого пользователь подтвердил успешный запуск бота.

## Ссылки

- [Termux на F-Droid](https://f-droid.org/packages/com.termux/)
- [Установка через pip в другое окружение](https://pip.pypa.io/en/stable/topics/python-option/)
- [Библиотека libxslt в Termux](https://github.com/termux/termux-packages/blob/master/packages/libxslt/build.sh)
- [Обсуждение сборки Rust-пакетов на Android/Termux](https://github.com/huggingface/tokenizers/issues/1902)
- [README версии бота](codex-chlhl_game_bot/README.md)
