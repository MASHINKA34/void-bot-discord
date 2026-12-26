# Void Bot

Discord-бот на [disnake](https://docs.disnake.dev/): игра «Бункер», приветствие новичков
и фильтр запрещённых слов.

## Запуск в PowerShell

Для первого запуска создайте окружение и заполните `.env`.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path -LiteralPath .env)) { Copy-Item -LiteralPath .env.example -Destination .env }
```

Укажите `DISCORD_TOKEN` и замените ID из примера своими. Если заполнен `TEST_GUILD_IDS`,
слэш-команды регистрируются на перечисленных серверах. Для глобальной регистрации
оставьте это поле пустым.

```powershell
.\.venv\Scripts\python.exe main.py
```

### Подключение к Discord

Бот использует один сетевой клиент для входа, событий, слэш-команд и кнопок.
Значение `DISCORD_PROXY` читается при запуске.

| Значение | Подключение |
| --- | --- |
| `auto` или пусто | В Windows используется системный HTTP-прокси для HTTPS. Если он не задан или Discord в исключениях, подключение прямое. В других ОС подключение прямое. |
| `off` | Всегда напрямую |
| `http://127.0.0.1:8080` | Пример явного адреса. Укажите адрес и порт своего HTTP-прокси. |

Если бот онлайн, но Discord пишет «Приложение не отвечает», найдите в логе
`action=start-game` и строки с тем же `request_id`. Поле `acknowledged` показывает,
успел ли бот подтвердить команду. Discord ждёт [первый ответ в течение 3 секунд](https://docs.discord.com/developers/interactions/receiving-and-responding).
Для подробных логов задайте `LOG_LEVEL=DEBUG`. По умолчанию используется `INFO`.

Проверка без подключения к Discord и без реального токена

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## Структура

```
main.py                     точка входа
bot/
  client.py                 класс бота, загрузка расширений
  config.py                 настройки из окружения
  diagnostics.py            журнал команд и кнопок, скрытие секретов
  storage.py                настройки серверов, JSON с атомарной записью
  cogs/
    bunker.py               слэш-команды игры «Бункер»
    greetings.py            приветствие, автовыдача роли, /welcome
    moderation.py           фильтр запрещённых слов
    owner.py                load / unload / reload
  bunker/
    character.py            пул характеристик
    player.py               игрок и его карточка
    session.py              состояние партии, голосование
    story.py                сценарии катастрофы
    views.py                кнопки открытия характеристик и голосования
  data/
    characters.json         характеристики
    scenarios.json          сценарии
    welcome_gifs.txt        гифки для приветствия
    banned_words.txt        запрещённые слова
storage/guilds.json         настройки серверов, создаётся ботом (в .gitignore)
```

## Настройка приветствия

Задаётся прямо в Discord, отдельно для каждого сервера. Нужно право «Управление сервером».

| Команда | Действие |
| --- | --- |
| `/welcome show` | показать текущие канал и роль |
| `/welcome channel <канал>` | выбрать канал приветствий |
| `/welcome role <роль>` | выбрать роль для автовыдачи |
| `/welcome off <канал\|роль\|всё>` | отключить |
| `/welcome test` | отправить пример приветствия |

Значения `WELCOME_CHANNEL_ID` и `AUTOROLE_ID` из `.env` используются как умолчания
для серверов, где `/welcome` ещё не настраивали.

## Перенос настроек между хостами

Команды владельца бота:

| Команда | Действие |
| --- | --- |
| `!backup` | прислать `storage/guilds.json` файлом в чат |
| `!restore` | загрузить настройки из прикреплённого к сообщению файла |

`!restore` полностью заменяет текущие настройки содержимым файла.

## Требуемые права бота

`Manage Channels`, `Manage Roles`, `Manage Messages`, `View Channel`, `Send Messages`,
`Embed Links`, `Attach Files` (картинки сценариев и резервные копии).
Привилегированные интенты: `Server Members`, `Message Content`.

## Настройка данных

| Файл | Что редактировать |
| --- | --- |
| `bot/data/characters.json` | категории и варианты характеристик |
| `bot/data/scenarios.json` | заголовок, описание, цвет и картинка сценария |
| `bot/data/banned_words.txt` | слова через пробел или с новой строки |
