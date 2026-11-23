# OAuth-приложение Яндекса

Создаётся на https://oauth.yandex.ru/client/new/id/ — тип «Для авторизации пользователей», платформа «Веб-сервисы».
НЕ через https://oauth.yandex.ru/client/new («Для доступа к API или отладки»): у такого приложения Redirect URI
жёстко зафиксирован на `https://oauth.yandex.ru/verification_code`, и пользователь не сможет подключить кабинет
через сервис. Тип приложения после создания не меняется.
Ограничение типа «Для авторизации пользователей»: не более 3 групп прав (группа — часть scope до двоеточия).
Лимит подтверждён формой («Превышено количество доступов в разных сервисах»), поэтому набор — 3 группы:
`login`, `direct`, `metrika`. `wordstat:api` в это приложение не входит (см. ниже).
ClientID и Client secret хранятся только в `.env` (`YANDEX_CLIENT_ID`, `YANDEX_CLIENT_SECRET`), в репозиторий не попадают.

## Права доступа (раздел «Доступ к данным»)

| Право в форме | Scope | Зачем |
|---|---|---|
| Доступ к логину, имени и фамилии, полу | `login:info` | Вход, имя пользователя в интерфейсе |
| Доступ к адресу электронной почты | `login:email` | Контакт владельца, уведомления (например, об остановке по порогу бюджета) |
| Использование API Яндекс.Директа | `direct:api` | Кампании, объявления, Reports API, прогноз бюджета, баланс |
| Получение статистики, чтение параметров своих и доверенных счётчиков | `metrika:read` | Цели и статистика Метрики |
| Создание счётчиков, изменение параметров своих и доверенных счётчиков | `metrika:write` | Создание и правка целей |
| Загрузка офлайн данных | `metrika:offline_data` | Офлайн-конверсии (А-03): подтверждённые записи и оплаты вне сайта |

Права Яндекс ID выбираются на шаге «Права доступа к данным пользователей → Основные».
Пользователь идентифицируется по `id` из `https://login.yandex.ru/info`
(см. https://yandex.ru/dev/id/doc/ru/user-information).

Добавлять не нужно: `partner_office:advmarkup` (прямой API ОРД, для агентств; Директ маркирует сам),
`metrika:expenses`, `audience:*`.

## Вордстат (опционально, Yandex Cloud Search API)

Старое OAuth-API Вордстата закрыто; Вордстат теперь входит в Yandex Cloud Search API v2
(https://yandex.ru/support2/wordstat/ru/content/api-wordstat). Данные не зависят от пользователя,
поэтому используется ключ сервисного аккаунта сервиса, а не токен владельца кабинета.

1. Yandex Cloud: каталог с привязанным платёжным аккаунтом.
2. Сервисный аккаунт с ролью `search-api.webSearch.user` на каталог.
3. API-ключ сервисного аккаунта с областью действия `yc.search-api.execute`.
4. В `.env`: `WORDSTAT_API_KEY`, `WORDSTAT_FOLDER_ID`.

Запрос: `POST https://searchapi.api.cloud.yandex.net/v2/wordstat/topRequests`,
заголовок `Authorization: Api-Key <ключ>`, в теле `folderId`
(см. https://aistudio.yandex.ru/docs/ru/search-api/operations/wordstat-gettop.html).
Платно (тарифы Search API). Если ключ не задан, сервис работает без частотности.

## Redirect URI

- отладка (ручное получение токена): `https://oauth.yandex.ru/verification_code`
- разработка: `http://localhost:18743/auth/yandex/callback`
- продакшен: `https://shoutout.katlex.com/auth/yandex/callback`

(путь уточнить под реализацию; значение задаётся через `YANDEX_REDIRECT_URI`)

## Запрос прав в коде

Одно приложение, разные наборы прав через параметр `scope` в `https://oauth.yandex.ru/authorize`:

- вход в сервис: `scope=login:info login:email` (без параметра `scope` Яндекс запросил бы все права приложения);
- подключение кабинета: `scope=direct:api metrika:read metrika:write metrika:offline_data`
  и `force_confirm=yes`, чтобы пользователь мог выбрать другой аккаунт (кабинет Директа может принадлежать другому логину, Ф-01).

## После создания приложения

1. Директ → Инструменты → API: принять условия, включить песочницу.
2. Подать заявку на доступ к API с ClientID этого приложения: сначала тестовый, затем полный доступ.
