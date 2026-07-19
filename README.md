# HT2 WAY Tool

**HT2 WAY Tool** — графический просмотрщик и редактор файлов дорожной сети
`*.way` для **Hard Truck 2: King of the Road / Дальнобойщики 2**.

> Версия: 1.3.0

**Описание для GitHub:**

> GUI viewer, inspector, importer and exporter for Hard Truck 2: King of the Road `.way` road-network files.

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/Platform-Windows-0078D4?logo=windows&logoColor=white)

## Возможности

* Открытие и одновременная работа с несколькими `.way` файлами.
* Просмотр сегментов `RSEG → VDAT`, узлов `RNOD → POSN`, комнат `GROM` и
  геометрических переходов между комнатами.
* Масштабирование, панорамирование, ручное совмещение нескольких карт и
  карта-подсказка `map.jpg`.
* Редактирование свойств сегмента, ATTR, ширины и вершин; удаление внутренних
  VDAT-вершин, RNOD и целого RSEG с подтверждением.
* Свободное выделение лассо и групповое изменение всех полей ATTR.
* Импорт/экспорт JSON, экспорт SVG и CSV.
* Резервные копии до перезаписи в папке `_way_originals` и восстановление из
  них прямо из программы.
* Проверка `attr_a = 98`: связность концов и рекомендации без автоматического
  изменения файла.

## Важное ограничение

`attr_a = 98` не имеет подтверждённой универсальной расшифровки. В текущей
версии инструмент **только анализирует** такие сегменты: автоматическая
замена, пересчёт геометрии и применение «универсальных» шаблонов отключены.
После любой ручной правки обязательно проверяйте маршрут в игре.

## Быстрый старт

```powershell
python waytool.py
```

Или откройте файл сразу:

```powershell
python waytool.py path\to\map.way
```

В готовой Windows-сборке запускайте `HT2-WAY-Tool.exe`.

## Зависимости

Основная работа с `.way` использует стандартную библиотеку Python. Для окна
карты-подсказки `map.jpg` нужен Pillow:

```powershell
python -m pip install Pillow
```

Для сборки EXE нужен PyInstaller:

```powershell
python -m pip install PyInstaller
```

## Сборка EXE

В PowerShell из папки проекта:

```powershell
$assetRoot = (Get-Location).Path
python -m PyInstaller --noconfirm --clean --windowed --onefile `
  --name HT2-WAY-Tool --icon "$assetRoot\136.ico" `
  --add-data "$assetRoot\136.ico;." `
  --add-data "$assetRoot\map.jpg;." `
  --add-data "$assetRoot\WAYTOOL_GUIDE.md;." `
  --add-data "$assetRoot\ATTR_98_RESEARCH.md;." `
  --add-data "$assetRoot\CHANGELOG.md;." `
  --distpath release --workpath build_pyinstaller --specpath build_pyinstaller waytool.py
```

Результат появится в `release/HT2-WAY-Tool.exe`.

Если `map.jpg` не должен публиковаться, удалите его из параметров `--add-data`:
программа продолжит работать, просто без окна-подсказки.

## Документация

* [Руководство пользователя](WAYTOOL_GUIDE.md)
* [Бинарный формат WAY](HT2_WAY_FORMAT.md)
* [Исследование ATTR 98](ATTR_98_RESEARCH.md)
* [Журнал изменений](CHANGELOG.md)

Та же документация доступна в меню **Справка** программы.

## Публикация и игровые данные

В репозиторий намеренно не добавляются файлы карт игры (`*.way`), экспортные
JSON, резервные копии и тестовые папки: это пользовательские/игровые данные.
Для сообщения об ошибке приложите минимальный искусственный пример или
опишите шаги воспроизведения без распространения файлов игры.

## Авторство

Создано Nodder & OpenAI.
