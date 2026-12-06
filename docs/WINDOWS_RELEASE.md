# Підготовка випуску CyberForge для Windows 11 x64

## Збирання точного коміту

Потрібні нативні Windows 11 x64, CPython 3.12.16 x64, uv 0.13.7 і
Inno Setup 6.7.4. PyInstaller 6.22.3 і hooks 2026.10 встановлюються
із `uv.lock` у тимчасове середовище. Компілятор Inno Setup можна
розгорнути в новий тимчасовий каталог за допомогою
`release/windows/install_compiler.ps1`, який перевіряє Authenticode
офіційного пакета. Приготування на WSL допускається лише для архіву
коміту. Сам build виконується нативним Windows Python.
[PyInstaller Manual](https://www.pyinstaller.org/en/stable/),
[Inno Setup Downloads](https://jrsoftware.org/inno-setup/downloads).

У чистому checkout підготуйте архів поточного коміту:

```powershell
if (git status --porcelain) { throw "Потрібен чистий checkout." }
$sha = (git rev-parse HEAD).Trim()
$source = Join-Path $env:TEMP "cyberforge-source.tar"
git archive --format=tar "--output=$source" $sha
$uv = (Get-Command uv).Source
$inno = Join-Path $env:TEMP "cyberforge-inno"
./release/windows/install_compiler.ps1 -Destination $inno
uv run --no-project --python 3.12.16 python release/windows/build_release.py --archive $source --sha $sha --output "$env:TEMP/cyberforge-artifacts" --uv $uv --iscc "$inno/ISCC.exe"
```

Вихідний каталог має бути новим. Збирач перевіряє Git SHA в архіві,
створює повний onedir і перевіряє Qt platform plugin, WebEngine helper,
локалі/ресурси та Alembic revisions. Потім розпаковує готовий ZIP у
шлях із пробілами й кирилицею та запускає smoke з ізольованим Qt test
profile. Smoke запускає нативне вікно й внутрішній WebEngine документ.
Вхідні `.env`, локальні конфігурації та БД не включаються.
Windows Server 2022 CI має окремо маркований hosted manifest.
[Qt WebEngine deployment](https://doc.qt.io/qt-6/qtwebengine-deploying.html).

Manifest фіксує точний SHA, SHA-256 source archive і lockfile,
версії інструментів, Windows build, розміри та SHA-256 ZIP/інсталятора.
Опціональний підпис зовнішніх EXE використовує Windows SDK SignTool
з приватним ключем у certificate store. Передайте `--signtool`,
`--thumbprint` та HTTPS `--timestamp`. Збирач перевіряє цифрові
підписи доданих EXE, а хеші рахує після підписання. За замовчуванням
артефакти явно позначені як unsigned. [Сторонні ліцензії](../release/windows/THIRD_PARTY.md).

## Запуск і встановлення

Зіставте SHA-256 отриманих файлів із manifest з довіреного каналу.
У PowerShell використайте `Get-FileHash -Algorithm SHA256 <файл>`.
Для portable повністю розпакуйте ZIP і запустіть CyberForge.exe у
папці CyberForge. Для Inno Setup закрийте всі запущені копії CyberForge
і відкрийте інсталятор. Непідписана збірка може показати попередження
SmartScreen або бути заблокована чинною політикою. Дотримуйтеся
політики Windows та організації.
[Microsoft SmartScreen](https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/smartscreen-reputation).

Installer працює для поточного користувача. Стала ідентичність setup
використовує `%LOCALAPPDATA%\Programs\CyberForge`; активний onedir
має підкаталог SHA збірки та актуальний ярлик у Start. Це відокремлює
оновлений payload від файлів старих версій. ZIP і встановлена копія
відкривають той самий захищений AppLocalDataLocation. Видалення
прибирає керовані файли програми та ярлики. База, резервні копії,
налаштування й Credential Manager зберігаються. Перевстановлення
використовує наявний профіль. Для запуску встановленої або portable
копії Python, uv, WSL та IDE не потрібні.

Для автоматизованого lifecycle smoke використовуйте два фактичні
manifest різних SHA та `release/windows/verify_installation.py`.
Harness потребує PySide6 у build-середовищі та відмовляється запускатися,
якщо сталий AppId уже встановлено. Тимчасове тестове встановлення
використовує окремий від робочого Qt test profile. Вхідні каталоги
`--previous` і `--candidate` вказують на обидва результати збирання.
З одним `--candidate` harness перевіряє встановлення, блокування активного
екземпляра, видалення й повторне встановлення в новому ізольованому Qt
test profile.

## Кандидат для інтерактивного тестування власником

У нативному Windows-терміналі PowerShell у VS Code відкрийте каталог
підготовлених джерел із власним середовищем Python. Запуск:

```powershell
.\.venv\Scripts\cyberforge.exe --interactive-profile
```

Для нового checkout спочатку виконайте `uv sync --locked --python 3.12`.
У виправленому checkpoint запуск Windows без аргументів із джерел,
portable EXE або ярлика інсталятора відкриває стандартний захищений
профіль `%LOCALAPPDATA%\CyberForge\CyberForge\private`. Явний
`--private-profile` відкриває той самий шлях. Нова БД проходить міграції;
першого адміністратора створює користувач у початковому діалозі.
За наявності акаунтів застосунок відкриває базу без початкового діалогу.

`--interactive-profile` явно відкриває наявний профіль тестування
власника. За першого явного запуску створюється синтетичний урок.
Ізольоване автономне демо ініціалізується через
`--demo-profile --init-demo` і відкривається через `--demo-profile`.
Перед зміною профілю закрийте інший екземпляр.

У Провіднику відкрийте
`%LOCALAPPDATA%\CyberForge\CyberForge\CyberForge-interactive-v1\lesson-v1`.
Тут містяться `cyberforge.sqlite3`, захищений файл демонстраційних паролів
і `providers.json` з маршрутом та ідентифікатором профілю. Для перевіреної
копії БД увійдіть як адміністратор і виберіть **Адміністрування →
Резервні копії → Створити резервну копію**. Ключі API належать обліковому
запису Windows і зберігаються окремо у Credential Manager.
Канал сховища ключів для стандартного профілю — `stable`, для
інтерактивного — `interactive`. Кожен профіль має власні
`providers.json` і namespace `CyberForge/<channel>/<profile_id>/`.
У чистому стандартному профілі адміністратор зберігає ключ і явно
активує Groq або Gemini. До цього cloud-генерація недоступна. Вибір Mock
вимикає cloud-генерацію в стандартному конструкторі. Інтерактивний
конструктор підтримує також явну синтетичну Mock-генерацію, а demo працює
автономно. Release використовує налаштування профілю; явно налаштоване
development-середовище з джерел зберігає чинну підтримку `.env`.
Конструктори показують активний маршрут і джерело останньої успішної
генерації матеріалу. Для раніше збережених матеріалів без цих метаданих
інтерфейс показує «походження невідоме».

Профіль містить сім синтетичних облікових записів, дві групи та
навчальну публікацію. Відкрийте приватний файл випадкових паролів
`%LOCALAPPDATA%\CyberForge\CyberForge\CyberForge-interactive-v1\lesson-v1\demo-credentials.json`
локально. Увійдіть як `Administrator_demo`, відкрийте **Адміністрування →
Провайдери**, виберіть Groq або Gemini й модель, введіть ключ і натисніть
**Зберегти ключ**. **Перевірити з’єднання** запускає окремий хмарний запит.
**Активувати обраний режим** зберігає маршрут. Перевірте рядок
**Активний режим**. Заміна активного ключа потребує повторної активації.
Ключі зберігаються у Windows Credential Manager під поточним обліковим
записом. Для офлайн-тесту виберіть **Офлайн · Mock** і активуйте його.

Вийдіть та увійдіть як `teacher_demo_1` або `teacher_demo_2`. Створіть
синтетичний сценарій у конструкторі, згенеруйте й перегляньте лист,
збережіть його, потім створіть пов’язану Web-сторінку. Уточнення та
редагування також потребують перегляду й окремого збереження. Після
перевірки готовності опублікуйте сценарій і призначте його своїй групі.
Для перевірки проходження групи A увійдіть як `learner_demo_1`.
Для перегляду аналітики й експорту знову увійдіть як викладач.
