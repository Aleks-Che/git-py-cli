# git-py-cli

Консольный интерактивный TUI Git-клиент на Python (`Textual` + `Rich` + `pygit2`), созданный на базе ядра `git-py` без зависимости от `PySide6`.

## Содержание
- [Возможности и ограничения](#возможности-и-ограничения)
- [Требования](#требования)
- [Запуск без сборки](#запуск-без-сборки)
- [Сборка приложения](#сборка-приложения)
- [Инструкция для Ubuntu (22.04 / 24.04)](#инструкция-для-ubuntu-2204--2404)
- [Параметры командной строки и конфигурация](#параметры-командной-строки-и-конфигурация)
- [Горячие клавиши](#горячие-клавиши)
- [Разработка и тестирование](#разработка-и-тестирование)
- [Документация](#документация)

---

## Возможности и ограничения

### Основные функции
- **Полноэкранный TUI** с адаптивной раскладкой (работает в узких терминалах `80×24` и широких `110+` колонок):
  - `[1] References` — локальные/удалённые ветки (с tracking-счётчиками `↑/↓`), теги, stashes, remotes;
  - `[2] Commit Graph` — цветной граф коммитов на базе `core/graph_v2.py` (Unicode box-drawing и режим `--ascii`), WIP и stash узлы, поиск (`/`, `n`/`N`) и постраничная подгрузка (`L`);
  - `[3] Working Tree / Commit Details` — раздельные списки `Unstaged` и `Staged`, ввод `Summary`/`Description`, создание коммита, либо метаданные и список файлов выбранного коммита.
- **Рабочая директория:** пофайловый и пакетный `stage`/`unstage`, `commit`, `discard` файла или всех изменений, добавление в `.gitignore`, `Stop Tracking (Keep Local File)`, `Repair File Status` (исправление ложного `Modified` при CRLF/LF), удаление файла с диска (с подтверждением).
- **Ветки, теги и история:** `checkout`, создание/переименование/удаление веток, `fetch & checkout` и `reset local branch to remote`, создание/удаление тегов, `merge` (`--no-ff`), `rebase`, `cherry-pick`, `revert` (включая выбор `mainline`-родителя для merge-коммитов), `edit message`, `drop` и `squash` локальных коммитов.
- **Минимальная обработка конфликтов:** обнаружение конфликтов (собственных и внешних `git`-операций), верхний баннер со списком конфликтных файлов и безопасный `Abort` (`merge` / `rebase` / `revert`).
- **Удалённые репозитории и Stash:** `clone` (HTTPS и SSH), `fetch`, `pull`, `push`, управление remotes (`add`/`remove`), опциональный фоновый `auto-fetch`, `stash push` (tracked / + untracked / staged / один файл), `pop`, `apply`, `drop`.
- **Undo / Redo и настройки:** сессионный стек `CommandProcessor` (`Ctrl+Z` / `Ctrl+Y` и журнал `H`), JSON-настройки автора, SSH-ключей со встроенной генерацией `ed25519` (`ssh-keygen`), выбор темы (`textual-dark` / `textual-light`) и кодировки графа (`unicode` / `ascii`).

> **Осознанно исключено:** ИИ-функции, встроенный редактор разрешения конфликтов, просмотр/парсинг диффов, построчный staging, встроенный редактор файлов, просмотр изображений, история файла с diff/blame и любые зависимости от `PySide6`/Qt.

---

## Требования

| Компонент | Назначение |
| --- | --- |
| Python `>= 3.10` | Запуск приложения |
| `git` в `PATH` | Чтение статуса (`--no-optional-locks`), `rebase`, SSH-транспорт, `revert --mainline` |
| OpenSSH (`ssh`, `ssh-keygen`) | Опционально: SSH-репозитории и встроенная генерация ключей `ed25519` |

Python-зависимости (`pyproject.toml`): `pygit2>=1.12`, `rich>=13.7`, `textual>=1.0`.

---

## Запуск без сборки

Запускать `git-py-cli` можно прямо из исходного каталога, **не собирая** `.whl` или бинарник.

### Вариант 1: Прямой запуск из исходников через `PYTHONPATH` (вообще без установки пакета)

Устанавливаются только 3 библиотеки-зависимости, сам пакет `git-py-cli` не собирается и не устанавливается.

**Windows (PowerShell):**
```powershell
cd c:\work\git\my-repos\git-py-cli
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install pygit2 rich textual

$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m git_py_cli C:\path\to\your\repo
```

**Linux / macOS (bash/zsh):**
```bash
cd /path/to/git-py-cli
python3 -m venv .venv
.venv/bin/python -m pip install pygit2 rich textual

PYTHONPATH=src .venv/bin/python -m git_py_cli /path/to/your/repo
```

*(Также работает `python -m git_py_cli.main [PATH]`.)*

### Вариант 2: Editable-режим (`pip install -e .` — удобно для разработки и ежедневной работы)

Создаёт команду `git-py-cli` внутри `.venv`, но код читается напрямую из `src/` без пересборки после правок.

**Windows (PowerShell):**
```powershell
cd c:\work\git\my-repos\git-py-cli
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\git-py-cli.exe C:\path\to\your\repo
```

**Linux / macOS (bash/zsh):**
```bash
cd /path/to/git-py-cli
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/git-py-cli /path/to/your/repo
```

---

## Сборка приложения

### 1. Сборка Python-пакетов (`.whl` и `.tar.gz`)

Подходит для переноса на другие машины, установки в `pipx` или локального распространения. В собранный `.whl` автоматически включаются CSS-стили `styles.tcss` и консольная команда `git-py-cli`.

**Через `build` (создаёт и `.whl`, и `.tar.gz` в `dist/`):**
```bash
# Внутри активированного .venv (или через путь к python в .venv)
python -m pip install build
python -m build
```

**Или только `.whl` штатным `pip` (без установки `build`):**
```bash
python -m pip wheel --no-deps -w dist .
```

**Установка собранного `.whl`:**
```bash
# В изолированное виртуальное окружение:
python -m pip install dist/git_py_cli-0.1.0-py3-none-any.whl

# Или как глобальную пользовательскую CLI-команду через pipx:
pipx install dist/git_py_cli-0.1.0-py3-none-any.whl
```

### 2. Сборка автономного исполняемого файла (без установленного Python, через PyInstaller)

> **Важно:** системный `git` (и `ssh` для SSH-репозиториев) всё равно должен присутствовать в `PATH` целевой машины.

**Windows (PowerShell):**
```powershell
cd c:\work\git\my-repos\git-py-cli
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\.venv\Scripts\pyinstaller.exe `
  --onefile `
  --name git-py-cli `
  --paths src `
  --add-data "src\git_py_cli\tui\styles.tcss;git_py_cli\tui" `
  --collect-all textual `
  --collect-all pygit2 `
  src\git_py_cli\main.py
```
Готовый файл: `dist\git-py-cli.exe`.

**Linux / Ubuntu (bash):**
```bash
cd /path/to/git-py-cli
.venv/bin/python -m pip install pyinstaller
.venv/bin/pyinstaller \
  --onefile \
  --name git-py-cli \
  --paths src \
  --add-data "src/git_py_cli/tui/styles.tcss:git_py_cli/tui" \
  --collect-all textual \
  --collect-all pygit2 \
  src/git_py_cli/main.py
```
Готовый файл: `dist/git-py-cli` (можно скопировать в `~/.local/bin/git-py-cli` или `/usr/local/bin/git-py-cli`).

---

## Инструкция для Ubuntu (22.04 / 24.04)

### Шаг 1. Установка системных пакетов

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip git openssh-client
```

Если вы ставите на архитектуру или версию Python, для которой нет готового бинарного wheel `pygit2` (например, нестандартный ARM/новый Python), дополнительно установите сборочные заголовки `libgit2`:
```bash
sudo apt install -y libgit2-dev pkg-config build-essential python3-dev
```

Проверьте версии:
```bash
python3 --version   # требуется >= 3.10
git --version
```

### Шаг 2. Получение исходного кода

```bash
cd ~/projects
git clone <URL-репозитория-git-py-cli> git-py-cli
cd git-py-cli
```
*(Либо скопируйте каталог `git-py-cli` на Ubuntu-машину.)*

### Шаг 3. Выбор способа запуска / установки

На **Ubuntu 24.04** действует PEP 668 (`externally-managed-environment`), поэтому системный `pip install` без виртуального окружения запрещён. Используйте один из трёх рекомендованных способов ниже.

#### Способ A: Запуск без сборки (в `.venv`)
```bash
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install pygit2 rich textual

# Запуск на текущем или указанном репозитории:
PYTHONPATH=src .venv/bin/python -m git_py_cli /path/to/repo
```

#### Способ B: Установка через `.venv` + глобальный вызов `git-py-cli` из любого каталога
```bash
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .

# Добавить симлинк в ~/.local/bin (обычно уже в PATH на Ubuntu):
mkdir -p ~/.local/bin
ln -sf "$(pwd)/.venv/bin/git-py-cli" ~/.local/bin/git-py-cli

# Если ~/.local/bin ещё не в PATH:
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc
source ~/.bashrc

# Проверка и запуск из любого Git-репозитория:
git-py-cli --version
cd /path/to/any-git-repo
git-py-cli
```

#### Способ C: Установка через `pipx` (чистая изолированная CLI-утилита)
```bash
sudo apt install -y pipx
pipx ensurepath
# Переоткройте терминал или выполните: source ~/.bashrc

# Установка прямо из каталога проекта (или из dist/git_py_cli-*.whl):
pipx install /path/to/git-py-cli

# Запуск откуда угодно:
git-py-cli /path/to/repo
```

### Шаг 4. Сборка пакета или бинарника на Ubuntu

**Сборка `.whl` / `.tar.gz`:**
```bash
.venv/bin/python -m pip install build
.venv/bin/python -m build
ls -lh dist/
```

**Сборка автономного бинарника (`dist/git-py-cli`):**
```bash
.venv/bin/python -m pip install pyinstaller
.venv/bin/pyinstaller \
  --onefile \
  --name git-py-cli \
  --paths src \
  --add-data "src/git_py_cli/tui/styles.tcss:git_py_cli/tui" \
  --collect-all textual \
  --collect-all pygit2 \
  src/git_py_cli/main.py

./dist/git-py-cli --version
```

### Шаг 5. Рекомендации и частые проблемы на Ubuntu

- **Ошибка `externally-managed-environment`:** не запускайте `pip install` в системный Python — используйте `.venv` (Способ A/B) или `pipx` (Способ C).
- **Искажённые рамки или символы графа (SSH / TTY без UTF-8 шрифтов):** убедитесь, что локаль UTF-8 (`export LANG=C.UTF-8`), либо запускайте с флагом `--ascii`:
  ```bash
  git-py-cli --ascii /path/to/repo
  ```
- **Тусклые цвета в `tmux` / `screen`:** включите TrueColor (`export COLORTERM=truecolor`, в `~/.tmux.conf`: `set -g default-terminal "tmux-256color"`).
- **Права на SSH-ключ:** при ручном переносе ключа на Ubuntu установите права `chmod 700 ~/.ssh && chmod 600 ~/.ssh/git-py-cli-ed25519`. При генерации ключа через `Settings → Generate SSH Key…` каталог и права выставляются автоматически.
- **Прогон тестов на Ubuntu:**
  ```bash
  .venv/bin/python -m pip install -e ".[dev]"
  .venv/bin/python -m ruff check src/ tests/
  .venv/bin/python -m pytest -v
  ```

---

## Параметры командной строки и конфигурация

```bash
git-py-cli [PATH] [--config PATH] [--ascii] [--version]
```

- `PATH` — путь к репозиторию или любой его подпапке (если не указан, ищется репозиторий от текущей директории, затем последний `active_repo`).
- `--config PATH` — переопределить путь к JSON-файлу настроек (также поддерживается переменная окружения `GIT_PY_CLI_CONFIG`).
- `--ascii` — рисовать граф коммитов чистыми ASCII-символами (`| * @ / \ - +`).
- `--version` — вывести версию и выйти.

### Расположение файла настроек по умолчанию
- **Windows:** `%APPDATA%\git-py-cli\config.json`
- **Ubuntu / Linux:** `$XDG_CONFIG_HOME/git-py-cli/config.json` (по умолчанию `~/.config/git-py-cli/config.json`)
- **macOS:** `~/Library/Application Support/git-py-cli/config.json`

---

## Горячие клавиши

| Клавиша | Действие |
| --- | --- |
| `1` / `2` / `3` | Фокус: Ссылки / Граф коммитов / Статус-Коммит |
| `[` / `]` | Показать / скрыть левую или правую панель |
| `j` / `k` / `↑` / `↓` | Навигация по спискам и графу |
| `Enter` | Основное действие (checkout ветки / выбор коммита / toggle файла) |
| `m` | Контекстное меню действий для выделенного элемента |
| `Space` / `a` / `u` | Stage/Unstage файла / Stage All / Unstage All |
| `c` / `Ctrl+S` | Фокус на поле коммита / создать коммит |
| `/` / `n` / `N` / `L` | Поиск коммитов / следующее / предыдущее / загрузить ещё |
| `b` / `t` | Создать ветку / создать тег |
| `f` / `p` / `P` / `R` | Fetch / Pull / Push / управление remotes |
| `s` / `S` | Stash Push / Stash Pop |
| `A` | Abort активного конфликта (`merge` / `rebase` / `revert`) |
| `Ctrl+Z` / `Ctrl+Y` / `H` | Undo / Redo / История действий |
| `o` / `,` / `r` | Репозиторий (Open/Init/Clone) / Настройки / Обновить |
| `?` / `q` | Справка / Выход |

---

## Разработка и тестирование

**Ubuntu / Linux / macOS:**
```bash
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m ruff check src/ tests/
.venv/bin/python -m pytest
```

**Windows (PowerShell):**
```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m ruff check src/ tests/
.\.venv\Scripts\python.exe -m pytest --basetemp .pytest_tmp -p no:cacheprovider
```
*(Флаг `--basetemp` нужен на Windows, если доступ к системному `%TEMP%\pytest-of-*` ограничен.)*

---

## Документация
- [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md) — поэтапный план реализации и чек-лист.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — архитектура слоёв, потоки данных и макет TUI.
- [docs/DEVELOPMENT_RULES.md](docs/DEVELOPMENT_RULES.md) — жёсткие архитектурные правила и инварианты.
- [docs/TEST_PLAN.md](docs/TEST_PLAN.md) — матрица тестирования и целевые метрики производительности.

Лицензия — [Apache License 2.0](LICENSE).
