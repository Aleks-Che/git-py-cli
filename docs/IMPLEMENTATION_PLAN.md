# План создания консольного приложения `git-py-cli`

Документ определяет поэтапный план создания автономного консольного (TUI) Git-клиента `git-py-cli` на базе кодовой базы и архитектуры GUI-приложения `git-py`.

Связанные проектные документы:
- [ARCHITECTURE.md](ARCHITECTURE.md) — слои, потоки данных, макет TUI и асинхронность.
- [DEVELOPMENT_RULES.md](DEVELOPMENT_RULES.md) — обязательные архитектурные ограничения и стиль кода.
- [TEST_PLAN.md](TEST_PLAN.md) — структура тестов, сценарии и критерии проверки.

---

## 1. Цели и границы проекта

### Цель
Создать быстрый кроссплатформенный **полноэкранный интерактивный TUI-клиент** для Git на Python (`Textual` + `Rich` + `pygit2` + системный `git` CLI), перенеся проверенное Git-ядро (`core/`), паттерн Command (Undo/Redo) и ключевые рабочие сценарии из `git-py`, полностью отказавшись от `PySide6` и тяжёлых подсистем GUI.

### Что входит в базовый функционал
1. **Управление репозиториями:** открытие (из текущей директории, аргумента CLI или диалога), инициализация (`init`), клонирование (`clone` по HTTPS/SSH), список недавних репозиториев, корректная работа со связанными worktree.
2. **Рабочая директория и коммиты (WIP):** раздельные списки `Unstaged` / `Staged` файлов со статусами, пофайловый и пакетный `stage` / `unstage`, ввод `Summary` и `Description`, создание коммита, `discard` файла и всех изменений, добавление в `.gitignore`, снятие отслеживания (`stop tracking`), восстановление метаданных индекса (`repair file status`), удаление файла с диска (с подтверждением).
3. **Цветной граф коммитов в терминале:** перенос алгоритма раскладки `core/graph_v2.py` (из `git-py`) с отрисовкой Unicode box-drawing (`│ ● ╭ ╮ ╰ ╯ ─ ┼ ├ ┤ ┴`) и высококонтрастной терминальной палитрой (плюс режим `--ascii`), метки веток/тегов/WIP/stash, постраничная подгрузка истории, поиск коммитов (`/`), просмотр метаданных коммита и списка затронутых файлов (без диффа).
4. **Ветки и теги:** дерево `Local` (с tracking-счётчиками `↑/↓`), `Remote`, `Tags`, `Stashes`, `Remotes`; `checkout` ветки/коммита, создание/переименование/удаление веток, `fetch & checkout` удалённой ветки, `reset local branch to remote` (с подтверждением), создание и удаление тегов.
5. **Операции над историей:** `merge` (с поддержкой `no_ff`), `rebase`, `cherry-pick`, `revert` (включая выбор `mainline`-родителя для merge-коммитов), редактирование сообщения, `drop` и `squash` локальных коммитов.
6. **Минимальная обработка конфликтов (без редактора):** обнаружение конфликтов (собственных и внешних), верхний баннер со списком конфликтных путей, подсказка о разрешении во внешнем инструменте и команда `Abort` (`merge` / `rebase` / `revert`).
7. **Удалённые репозитории:** `fetch`, `pull`, `push`, управление remote (`add` / `remove`), опциональный фоновый `auto-fetch`, поддержка SSH-ключей и настраиваемого таймаута `push`.
8. **Stash:** `push` (всё / с untracked / только staged / один файл), `pop`, `apply`, `drop` с понятной диагностикой блокировок файлов Windows.
9. **Undo / Redo в рамках сессии:** `CommandProcessor` без Qt, стек команд (`Ctrl+Z` / `Ctrl+Y`) и модальное окно истории действий.
10. **Конфигурация и SSH:** JSON-конфиг без Qt, настройки автора (`git config` или ручные), управление SSH-ключами и встроенная генерация `ed25519`-ключа через `ssh-keygen`.

### Что намеренно исключено
- **Без ИИ:** нет генерации сообщений коммита, нет AI-разрешения конфликтов, нет HTTP-клиента LLM, настроек провайдеров и редактора промптов (`ai_client.py`, `ai_config.py`, `ai_conflicts.py`, `staged_diff.py`, `ai_settings_viewmodel.py`).
- **Без решения конфликтов:** нет трёхстороннего редактора конфликтов, выбора строк/сторон, черновиков решений и команд `ResolveConflictCommand` / `CompleteMergeCommand` / `ContinueRebaseCommand` (`conflict_resolution.py`, `conflict_editor_viewmodel.py`).
- **Без просмотра диффа и производных инструментов:** нет парсинга и отображения unified diff, построчного staging/unstaging, режима Full Document, редактирования файлов из diff, просмотра изображений, копирования диффа, истории файла и blame (`diff_parser.py`, `file_diff.py`, `file_edit.py`, `file_history.py`, `blame.py`, `image_preview.py`, `avatar.py`).
- **Без Qt / GUI-специфики:** нулевая зависимость от `PySide6`; нет drag-and-drop (заменён контекстным меню и горячими клавишами), нет встроенного эмулятора терминала (`terminal_widget.py`), нет настроек геометрии Qt-окон и сплиттеров.

---

## 2. Стек и зависимости

| Компонент | Версия / инструмент | Назначение |
| --- | --- | --- |
| Python | `>= 3.10` | Базовый рантайм |
| `textual` | `>= 1.0` | Полноэкранный TUI-фреймворк, виджеты, модальные экраны, CSS, асинхронный цикл и `Pilot` для тестов |
| `rich` | `>= 13.7` | Рендер цветного Unicode-графа (`Text`), статусных бейджей и форматированного текста |
| `pygit2` | `>= 1.12` | Прямая работа с Git-репозиторием через libgit2 |
| `git` CLI | в `PATH` | Статус (`--no-optional-locks`), `rebase`, SSH-транспорт, `revert --mainline`, `index_repair` |
| OpenSSH (`ssh`, `ssh-keygen`) | в `PATH` (опционально) | SSH-аутентификация и генерация `ed25519`-ключей |
| Dev-инструменты | `pytest>=7.0`, `pytest-asyncio>=0.23`, `ruff>=0.3` | Модульные, ViewModel и TUI-тесты, линтер |

Сборка: `setuptools` с `src`-layout (`src/git_py_cli/`) и консольной точкой входа:
```toml
[project.scripts]
git-py-cli = "git_py_cli.main:main"
```

---

## 3. Карта переноса из `git-py` в `git-py-cli`

`git-py-cli` развивается как **автономный репозиторий** — нужные чистые модули переносятся с очисткой от исключённых функций и переходом на импорты `git_py_cli.*`.

### 3.1. Слой `core/`

| Модуль в `git-py/src/core/` | Действие | Целевой модуль в `git-py-cli/src/git_py_cli/core/` | Примечания по переносу |
| --- | --- | --- | --- |
| `exceptions.py` | Перенести | `exceptions.py` | Сохранить всю иерархию доменных исключений (`GitError`, `MergeConflictError`, `RebaseConflictError`, `AuthError`, `StashSaveError` и др.) |
| `models.py` | Очистить и перенести | `models.py` | Оставить `CommitInfo`, `BranchInfo`, `TagInfo`, `StashInfo`, `FileChange`, `FileStatus`, `RemoteInfo`, `BranchAttribution`; удалить `DiffEntry`, `FileContent` |
| `status.py` | Перенести | `status.py` | Оставить чтение через `git --no-optional-locks status --porcelain=v1 -z` (без записи индекса и удержания GIL) |
| `repository.py` | Очистить и перенести | `repository.py` | Сохранить `open`, `init`, `clone`, `release_handles`, `close`, `branches`, `tags`, `stash_list`, `get_status`, `get_history`, `get_all_history`, `count_all_history`, `get_commit`, `get_commit_changes`; удалить `get_commit_diff_text`, `get_stash_diff_text`, `get_commit_file_diff_text`, `get_workdir_diff_text`, `read_file_content` |
| `operations.py` | Очистить, перенести и дополнить | `operations.py` | Удалить импорты `diff_parser`/`file_diff`, функции `commit_file_diff_text`, `stage_diff_line`, `unstage_diff_line` и `complete_merge`/`complete_rebase_continue`/`complete_revert`; добавить `stage_file`, `stage_files`, `unstage_file`, `unstage_files` (с `index.read(force=True)` и единой записью пакета), вынеся работу с `pygit2.Index` из ViewModel в Core |
| `graph_v2.py` | Перенести | `graph_v2.py` | Перенести без изменения алгоритма раскладки и `ColorAssigner`; цветовая палитра для терминала маппится по `color_index` в слое `tui/theme.py` |
| `worktree_status.py` | Перенести | `worktree_status.py` | Оставить `read_worktree_status`, `read_other_worktree_changes`, `read_branch_worktrees`, `find_branch_worktree`, `read_conflict_state` (упростив `read_worktree_status` — убрать `selected_version` для diff) |
| `tracking.py` | Перенести | `tracking.py` | Для команды `Stop Tracking (Keep Local File)` |
| `index_repair.py` | Перенести | `index_repair.py` | Для команды `Repair File Status` (устранение ложного `Modified` при CRLF/LF) |
| `diff_parser.py`, `file_diff.py`, `staged_diff.py`, `conflict_resolution.py`, `file_edit.py`, `file_history.py`, `blame.py` | **Удалить (не переносить)** | — | Исключено требованиями (diff, AI, conflict editor, blame/file history) |

### 3.2. Слой `utils/`

| Модуль в `git-py/src/utils/` | Действие | Целевой модуль в `git-py-cli/src/git_py_cli/utils/` | Примечания |
| --- | --- | --- | --- |
| `config.py` | Переработать без Qt и ИИ | `config.py` | Заменить `QStandardPaths` на кроссплатформенный чистый Python (`%APPDATA%\git-py-cli`, `~/.config/git-py-cli`, `~/Library/Application Support/git-py-cli`); убрать `ai`, `window_size`, `splitter_sizes`, `graph_configs`, `diff_view_mode`, `file_editor_*`, `file_history_*`, `blame_*`; сохранить атомарную запись с `Lock`, нормализацию и сохранение неизвестных ключей |
| *(из `clone_dialog.py` / `settings_dialog.py`)* | Вынести в утилиту | `ssh.py` | Чисто-Python обёртка `find_ssh_keygen()` и `generate_ssh_key_pair()` (`ssh-keygen -t ed25519`), без дублирования в UI |
| `signals.py` | Заменить | `events.py` | Лёгкий типизированный класс `Event` (подписка/отписка/emit) без Qt и без Textual |
| `async_worker.py`, `latest_worker.py` | Заменить | `task_runner.py` | Абстракция `TaskRunner` (синхронный режим для тестов + потоковый исполнитель с сериализацией мутаций и `call_from_thread` для Textual) |
| `ai_client.py`, `ai_config.py`, `ai_conflicts.py`, `avatar.py`, `image_preview.py`, `theme.py`, `debug_mode.py` | **Удалить (не переносить)** | — | ИИ и Qt-специфика (TUI-темы и палитра живут в `tui/theme.py`) |

### 3.3. Слой `viewmodels/`

| Модуль в `git-py/src/viewmodels/` | Действие | Целевой модуль в `git-py-cli/src/git_py_cli/viewmodels/` | Примечания |
| --- | --- | --- | --- |
| `commands.py` | Очистить и отвязать от Qt | `commands.py` | `CommandProcessor` переводится с `QObject`/`Signal` на `utils/events.py`; удалить `StageDiffLineCommand`, `UnstageDiffLineCommand`, `SaveFileCommand`, `ResolveConflictCommand`, `CompleteMergeCommand`, `ContinueRebaseCommand`; добавить `AbortMergeCommand` и `AbortRebaseCommand` (наряду с `AbortRevertCommand`, `is_noop=True`) |
| `branch_panel_viewmodel.py` | Отвязать от Qt | `branch_panel_viewmodel.py` | Перевод сигналов на `Event`; сохранение `_suppress_same_name_remotes` и `_compute_branch_data` |
| `commit_panel_viewmodel.py` | Сильно упростить и отвязать от Qt | `commit_panel_viewmodel.py` | Оставить статус (`staged_files_detailed`, `unstaged_files`), `stage`/`unstage`/`stage_all`/`unstage_all` (через `core.operations`), `commit_summary`/`commit_description`; убрать AI, diff, image, file_editor |
| `graph_viewmodel.py` | Очистить и отвязать от Qt | `graph_viewmodel.py` | Оставить построение графа, WIP/stash узлы, приоритеты веток, пагинацию `load_more_commits`, поиск по DAG, `reveal_commit`; перевод асинхронности на `TaskRunner` |
| `main_viewmodel.py` | Очистить и отвязать от Qt | `main_viewmodel.py` | Оставить оркестрацию всех базовых операций, Undo/Redo, `_generation`/`is_busy` защиту, детект конфликтов и `abort_*`; убрать AI, diff, image, file_history, conflict_editor, clipboard/desktop-folder helpers |
| `ai_settings_viewmodel.py`, `conflict_editor_viewmodel.py`, `file_editor_viewmodel.py`, `file_history_viewmodel.py`, `repo_tabs_viewmodel.py` | **Удалить (не переносить)** | — | В TUI переключение репозиториев идёт через `RepoModal` и список `recent_repos` |

### 3.4. Слой `tui/` (создаётся с нуля на Textual + Rich)
Полная замена `src/ui/` — см. структуру и макет в [ARCHITECTURE.md](ARCHITECTURE.md).

---

## 4. Критические инварианты из `git-py`, которые обязательно сохранить

При переносе кода из `git-py` нельзя потерять уже отработанные защитные механизмы:
1. **Изоляция `pygit2.Repository` по потокам:** каждый фоновый воркер открывает собственный `RepositoryManager` и закрывает его в `finally` (`release_handles()`), чтобы на Windows не блокировались pack-файлы и не было гонок libgit2.
2. **Перечитывание индекса перед коммитом и staging:** `index.read(force=True)` перед изменением индекса и созданием дерева коммита, чтобы внешние Git-операции не затирались устаревшим кэшем.
3. **Одинаковая подпись автора и коммиттера:** при обычном коммите без явного `committer` используется подпись `author` (включая timestamp и timezone), без подмены на дефолтную заглушку.
4. **`no_ff=True` при интерактивном merge + SAFE checkout:** обновление индекса и рабочей копии через `ensure_safe_tree_update` **до** создания merge-коммита, чтобы старые файлы не оставались в staged.
5. **Границы Undo/Redo:**
   - `PushCommand`, `FetchCommand`, `RepairFileStatusCommand`, `Abort*Command` имеют `is_noop=True` (не создают фиктивного отката в стеке).
   - `reset_local_branch_to_remote` и `delete_file_from_disk` идут в обход `CommandProcessor` и обязательно требуют подтверждения в `ConfirmModal` (кнопка по умолчанию — `Cancel`/`No`).
   - Ошибка Undo/Redo не выбрасывает команду из стека.
6. **Безопасность SSH и конфига:** `GIT_SSH_COMMAND` с корректным shell-экранированием и `IdentitiesOnly=yes`; перечитывание пути ключа из `config_path` перед каждой сетевой операцией; атомарная запись JSON-конфига под `_CONFIG_REPLACE_LOCK`.
7. **Чтение статуса без записи индекса:** `status.py` использует `git --no-optional-locks status --porcelain=v1 -z --untracked-files=all --no-renames --no-ahead-behind` с очисткой унаследованных `GIT_*` переменных окружения.

---

## 5. Поэтапный план реализации

### Этап 0: Инициализация проекта и каркас сборки
- [x] Инициализировать Git-репозиторий в `git-py-cli` (`main`), добавить `.gitignore` и `LICENSE` (Apache-2.0).
- [x] Создать `pyproject.toml` с зависимостями (`textual`, `rich`, `pygit2`), dev-зависимостями (`pytest`, `pytest-asyncio`, `ruff`), `src`-layout (`src/git_py_cli`), настройками Ruff (line-length 100, py310) и console script `git-py-cli = "git_py_cli.main:main"`.
- [x] Создать базовые файлы `README.md`, `AGENTS.md` (с правилами из `docs/DEVELOPMENT_RULES.md`) и `.github/workflows/ci.yml` (Ubuntu + Python 3.10/3.11/3.12, `libgit2-dev`, `ruff`, `pytest`).
- [x] Реализовать минимальную точку входа `src/git_py_cli/main.py` (разбор аргументов `path`, `--config`, `--ascii`, `--version`) и заглушку `src/git_py_cli/tui/app.py` (`GitPyCliApp`), запускающую пустой экран Textual с выходом по `q`.

**Критерии готовности (DoD):**
- `pip install -e ".[dev]"` завершается без ошибок; доступна команда `git-py-cli --version`.
- `ruff check src/ tests/` и smoke-тест `pytest tests/tui/test_smoke.py` зелёные.

---

### Этап 1: Перенос ядра (`core/`) и утилит (`utils/`)
- [x] Перенести и адаптировать импорты в `core/`: `exceptions.py`, `models.py` (без `DiffEntry`/`FileContent`), `status.py`, `graph_v2.py`, `tracking.py`, `index_repair.py`.
- [x] Перенести и очистить `core/repository.py` (убрать diff/file_content методы, сохранить `get_commit_changes`, `get_all_history`, `count_all_history`, `release_handles`, `clone`).
- [x] Перенести и очистить `core/operations.py`:
  - убрать `diff_parser`/`file_diff`, `commit_file_diff_text`, `stage_diff_line`, `unstage_diff_line`, `complete_merge`, `complete_rebase_continue`, `complete_revert`;
  - добавить `stage_file`, `stage_files`, `unstage_file`, `unstage_files` с `index.read(force=True)` и пакетной записью `index.write()`;
  - проверить, что `abort_merge`, `abort_rebase`, `abort_revert`, `conflicting_paths` полностью работоспособны.
- [x] Перенести и упростить `core/worktree_status.py` (`read_worktree_status`, `read_other_worktree_changes`, `read_branch_worktrees`, `find_branch_worktree`, `read_conflict_state`).
- [x] Реализовать `utils/events.py` (типизированный `Event`) и `utils/task_runner.py` (`SyncTaskRunner`, `ThreadedTaskRunner` с очередью мутаций `max_workers=1`).
- [x] Перенести и очистить `utils/config.py`: кроссплатформенный `default_config_path()` без Qt (поддержка `GIT_PY_CLI_CONFIG`), очищенный `_DEFAULT_CONFIG` (без `ai`, Qt-геометрии, diff/editor/blame), сохранение атомарной записи, нормализации и неизвестных ключей.
- [x] Вынести генерацию SSH-ключей в `utils/ssh.py` (`find_ssh_keygen`, `generate_ssh_key_pair`, чтение публичного ключа).
- [x] Портировать релевантные тесты в `tests/core/` и `tests/utils/` (репозиторий, операции, `no_ff` merge, `revert`, `stash` + блокировки, SSH-окружение, `graph_v2` и непрерывность цветов, `tracking`, `index_repair`, `worktree_status`, `config`, `ssh`).

**Критерии готовности (DoD):**
- В `core/` и `utils/` полностью отсутствуют импорты `PySide6`, `textual`, `rich` (проверяется отдельным тестом-гардом архитектуры).
- Все тесты `tests/core/` и `tests/utils/` проходят; бенчмарк `build_graph` на 5000 коммитах выполняется `< 1 с`.

---

### Этап 2: ViewModels и `CommandProcessor` без Qt
- [x] Перенести `viewmodels/commands.py`:
  - перевести `CommandProcessor` с `QObject`/`Signal` на `utils/events.py` (`stack_changed`, `error_occurred`);
  - перенести все базовые команды: `CommitCommand`, `CheckoutCommand`, `CheckoutCommitCommand`, `CreateBranchCommand`, `DeleteBranchCommand`, `RenameBranchCommand`, `MergeCommand`, `RebaseCommand`, `CherryPickCommand`, `RevertCommitCommand`, `DropCommitCommand`, `EditCommitMessageCommand`, `SquashCommitsCommand`, `PushCommand`, `PullCommand`, `FetchCommand`, `FetchAndCheckoutCommand`, `AddRemoteCommand`, `RemoveRemoteCommand`, `StashPushCommand`, `StashPushStagedCommand`, `StashSingleFileCommand`, `StashPopCommand`, `StashApplyCommand`, `StashDropCommand`, `DiscardFileCommand`, `DiscardChangesCommand`, `IgnoreCommand`, `StopTrackingCommand`, `RepairFileStatusCommand`, `CreateTagCommand`, `DeleteTagCommand` (добавить симметрично `CreateTagCommand`!), `AbortMergeCommand`, `AbortRebaseCommand`, `AbortRevertCommand`.
- [x] Перенести и отвязать от Qt `BranchPanelViewModel` (сигналы `references_changed`, `error_occurred`, подавление дублирующих remote-веток).
- [x] Перенести и очистить `CommitPanelViewModel` (только статус, `staged_files_detailed`, `unstaged_files`, `stage_file`/`unstage_file`/`stage_all`/`unstage_all`, `commit_summary`/`commit_description`; без diff, AI, image и редактора).
- [x] Перенести и очистить `GraphViewModel` (граф + WIP + stash + sibling worktrees, пагинация `load_more_commits`, поиск по DAG `search_commits`, `reveal_commit`, кэш приоритетов веток).
- [x] Перенести и очистить `MainViewModel`:
  - управление жизненным циклом репозитория (`open_repository`, `init_repository`, `clone_repository`, `close_repository`, `refresh_state`, `refresh_worktree`);
  - единая оркестрация фоновых задач через `TaskRunner` с `is_busy`, `busy_changed`, `_async_generation`;
  - перехват `MergeConflictError` / `RebaseConflictError` и чтение `read_conflict_state` → событие `conflict_state_changed(dict | None)` + методы `abort_active_operation()` (`abort_merge` / `abort_rebase` / `abort_revert`);
  - все verb-методы операций с ветками, тегами, коммитами, stash, remotes и Undo/Redo.
- [x] Написать модульные тесты в `tests/viewmodels/` (синхронный и асинхронный режимы `TaskRunner`, Undo/Redo границы, конфликт → abort, stale-generation guard).

**Критерии готовности (DoD):**
- В `viewmodels/` нет импортов `PySide6` и `textual` (проверяется тестом-гардом).
- Полный набор `tests/viewmodels/` проходит без запуска TUI.

---

### Этап 3: Каркас TUI, адаптивная раскладка и управление репозиториями
- [x] Реализовать `tui/theme.py` (контрастная палитра веток `TUI_BRANCH_PALETTE` на 41 цвет, стили статусов файлов и бейджей) и `tui/styles.tcss` (3-колоночный макет для широких экранов `≥ 110` колонок и адаптивный режим с переключением панелей для `80×24`).
- [x] Реализовать базовые переиспользуемые компоненты:
  - `tui/widgets/header_bar.py` — имя репозитория, текущая ветка / detached SHA, `↑N ↓M`, спиннер занятости;
  - `tui/modals/confirm_modal.py` — диалог подтверждения (фокус по умолчанию на `Cancel`/`No` для защиты от случайного `Enter`);
  - `tui/modals/input_modal.py` — универсальный ввод одного/двух полей с валидацией;
  - `tui/modals/action_menu.py` — контекстное меню действий с навигацией стрелками/`j`/`k` и горячими буквами;
  - `tui/modals/help_modal.py` — справочник горячих клавиш (`?`).
- [x] Реализовать `tui/modals/repo_modal.py`: список недавних репозиториев, ввод пути для `Open`, создание нового репозитория (`Init`), вкладка/кнопка `Clone` (связывается с сетью на Этапе 7).
- [x] Подключить `TextualTaskRunner` (обёртка вокруг `ThreadPoolExecutor` + `app.call_from_thread`) к `MainViewModel` в `GitPyCliApp`.
- [x] Обеспечить автоопределение Git-репозитория из аргумента `PATH` или текущей папки (`pygit2.discover_repository`); при отсутствии репозитория открывать `RepoModal`.
- [x] Добавить интеграционные тесты в `tests/tui/test_layout_and_repo.py` через `app.run_test()`.

**Критерии готовности (DoD):**
- Приложение запускается в терминале, открывает и инициализирует репозиторий, переключает фокус `1`/`2`/`3`/`Tab`, корректно закрывается по `q` и освобождает `RepositoryManager`.

---

### Этап 4: Цветной граф коммитов в терминале, поиск и детали коммита
- [x] Реализовать `tui/graph_renderer.py`:
  - точный рендер каждого `CellType` (0..12) в `rich.text.Text` с поддержкой двухцветных ячеек (`HORIZONTAL_PIPE`, `CROSS`, `BRANCH_LEFT` relay-split) и флага `direction`;
  - символы узлов: `●` (обычный коммит), `◉` (HEAD), `○` (WIP), `◆` (Stash);
  - режим `--ascii` (`| * / \ - +`) для терминалов без Unicode;
  - рендер приоритетной метки ветки/тега + индикатора `+N` (при нескольких ссылках на одном коммите) с цветами из `TUI_BRANCH_PALETTE`.
- [x] Реализовать `tui/widgets/graph_panel.py`:
  - эффективный прокручиваемый список строк графа (виртуализация / ленивое форматирование видимого окна, чтобы 500–5000 строк не тормозили интерфейс);
  - отображение строки состояния лимита («Показано N из M, нажмите L для загрузки ещё» + автоподгрузка у нижней границы);
  - встроенная панель поиска (`/`) по SHA, сообщению и автору с переходами `n` / `N` и `reveal_commit` для коммитов за пределами текущей страницы.
- [x] Реализовать `tui/widgets/commit_detail_panel.py`:
  - отображение полного SHA, короткого SHA, автора/даты, родителей, ссылок (ветки/теги), полного сообщения коммита;
  - список затронутых файлов (`A`/`M`/`D`/`R`/`T` + путь) из `get_commit_changes` — **строго без просмотра диффа**.
- [x] Написать unit-тесты `graph_renderer.py` (все 13 `CellType`, Unicode и ASCII, двухцветные пересечения) и TUI-тесты графа, поиска и деталей коммита.

**Критерии готовности (DoD):**
- Граф визуально и топологически совпадает с раскладкой `graph_v2.py` (включая WIP, stash, ветвления и merge); поиск находит старый коммит за лимитом и прокручивает к нему; рендер окна графа на 5000 коммитах укладывается в `< 1 с`.

---

### Этап 5: Рабочая директория (WIP), Staging и коммиты
- [x] Реализовать `tui/widgets/status_panel.py` и переключение правой панели (`StatusPanel` при выборе WIP-узла или нажатии `3` ↔ `CommitDetailPanel` при выборе коммита в графе).
- [x] Отобразить два раздельных списка: **Unstaged Files (N)** и **Staged Files (M)** с цветовыми кодами статусов (файл с частичными правками корректно показывается в обеих секциях).
- [x] Реализовать горячие клавиши и действия:
  - `Space` — stage / unstage выбранного файла;
  - `a` — Stage All, `u` — Unstage All;
  - `c` — фокус на поле `Summary`, опциональный `Description`, `Ctrl+S` (или кнопка `Commit`) — создание коммита через `CommitCommand`.
- [x] Подключить контекстное меню файла (`m`):
  - `Stage` / `Unstage`;
  - `Discard File Changes` (с `ConfirmModal` при превышении `discard_file_max_backup_bytes`);
  - `Discard All Changes` (обязательный `ConfirmModal`);
  - `Add to .gitignore` (файл или родительский каталог);
  - `Stop Tracking (Keep Local File)` (показывается только для tracked ignored-файлов);
  - `Repair File Status` (для tracked unstaged-файлов);
  - `Delete File from Disk` (обязательный `ConfirmModal`, вне `CommandProcessor`).
- [x] Настроить фоновый таймер опроса рабочей директории (`worktree_refresh_interval_ms`), который обновляет списки файлов и WIP-узел графа без сброса черновика сообщения коммита и курсора.
- [x] Написать TUI-тесты полного цикла: изменение файла → появление WIP → stage → ввод сообщения → commit → исчезновение WIP и появление нового коммита в графе.

**Критерии готовности (DoD):**
- Коммит включает только staged-изменения, использует настроенную подпись автора/коммиттера и корректно обновляет граф и статус.

---

### Этап 6: Ветки, теги, операции над историей и баннер конфликтов
- [x] Реализовать `tui/widgets/references_panel.py`: сворачиваемые секции `Local Branches`, `Remote Branches`, `Tags`, `Stashes`, `Remotes` с выделением текущей ветки `*`, tracking-индикаторов `↑N ↓M` и маркером соседнего worktree.
- [x] Реализовать операции с ветками из `ReferencesPanel` и `GraphPanel`:
  - `Enter` — `Checkout` локальной ветки (или `Fetch & Checkout` удалённой; если локальная с тем же именем уже существует — предложение `Reset local branch to remote` через `ConfirmModal`);
  - `b` — `Create Branch` (из HEAD или выбранного коммита);
  - меню `m` на ветке: `Checkout`, `Merge <branch> into <HEAD>` (`no_ff=True`), `Rebase <HEAD> onto <branch>`, `Rename`, `Delete` (с опцией force), `Reset local to remote` (для remote-ветки).
- [x] Реализовать операции с тегами: `t` — `Create Tag` (на выбранном коммите/ветке), меню `m` → `Delete Tag`.
- [x] Реализовать контекстное меню коммита (`m` в `GraphPanel`):
  - `Checkout Commit` (detached HEAD, с предупреждением);
  - `Create Branch Here`, `Create Tag Here`;
  - `Cherry-pick Commit`;
  - `Revert Commit` (для merge-коммита — выбор `Keep parent 1 / parent 2` в меню);
  - `Edit Commit Message`, `Drop Commit`, `Squash with Parent` (для локальных незапушенных коммитов).
- [x] Реализовать `tui/widgets/conflict_banner.py`:
  - автоматически появляется при `conflict_state_changed` (включая конфликты от внешнего `git`);
  - показывает тип операции (`merge` / `rebase` / `revert` / `cherry-pick`), список конфликтных путей и инструкцию «Resolve externally (IDE / git) or press [A] to Abort.»;
  - клавиша `A` / кнопка `Abort` вызывает `ConfirmModal` → `abort_active_operation()` (`AbortMerge`/`AbortRebase`/`AbortRevert`).
- [x] Написать TUI-тесты: переключение/создание/удаление веток, теги, fast-forward и `no_ff` merge, rebase, cherry-pick, revert и сценарий конфликта → отображение баннера → `Abort` → восстановление чистого состояния.

**Критерии готовности (DoD):**
- Все операции с ветками, тегами и историей работают без мыши; при конфликте нет краша или сырого трейсбека — пользователь видит понятный баннер и может безопасно выполнить `Abort`.

---

### Этап 7: Удалённые репозитории, сетевые операции и Stash
- [x] Реализовать фоновые сетевые операции с индикатором занятости в `HeaderBar` и блокировкой повторного запуска:
  - `f` — `Fetch`, `p` — `Pull`, `P` — `Push` (перечитывание `ssh_private_key` и `push_timeout_seconds` из конфига перед каждым вызовом).
- [x] Реализовать `tui/modals/remote_modal.py`: список remotes (`name`, `url`), добавление и удаление remote (`AddRemoteCommand`, `RemoveRemoteCommand`).
- [x] Доработать `RepoModal`: форма `Clone` (URL, локальный путь, быстрая кнопка «SSH Key…» → `SshKeyModal`, фоновое клонирование с прогресс-индикатором и автоматическим открытием).
- [x] Подключить таймер `auto-fetch` (управляется `auto_fetch_enabled` и `auto_fetch_interval_ms`, тихий пропуск при `is_busy`).
- [x] Реализовать операции `Stash`:
  - `s` — меню/диалог `Stash Push` (опциональное сообщение, режим: все tracked / + untracked / только staged);
  - `S` — `Stash Pop` верхнего элемента;
  - в `ReferencesPanel` и `GraphPanel` меню `m` на stash: `Pop`, `Apply`, `Drop` (с подтверждением);
  - в `StatusPanel` меню `m` на файле: `Stash Single File`;
  - дружелюбное отображение `StashSaveError` (при блокировке файла Windows показывается SHA сохранённого stash и проблемный путь).
- [x] Написать TUI-тесты с локальным bare-репозиторием: clone, fetch, push, pull, управление remote, полный цикл stash (`push` / `apply` / `pop` / `drop`).

**Критерии готовности (DoD):**
- Сетевые операции не замораживают TUI; локальный bare-remote полностью отрабатывает clone/fetch/pull/push; stash отражается в левой панели и на графе.

---

### Этап 8: Undo/Redo, история действий и настройки (Автор / SSH / TUI)
- [x] Привязать `Ctrl+Z` (Undo) и `Ctrl+Y` (Redo) в `GitPyCliApp` к `MainViewModel.undo()` / `redo()` (с защитой: когда фокус внутри текстового поля ввода коммита — не перехватывать локальный ввод; понятные toast-уведомления о том, какая команда отменена/повторена или почему Undo невозможен).
- [x] Реализовать `tui/modals/history_modal.py` (`H`): список выполненных команд в текущей сессии (`CommandProcessor.undo_entries()` / `redo_entries()` с меткой времени и маркером позиции Undo/Redo).
- [x] Реализовать `tui/modals/settings_modal.py` (`,`):
  - **Автор Git:** чекбокс `Use global git config (user.name / user.email)`, поля `author_name`, `author_email`;
  - **SSH:** поля `ssh_private_key`, `ssh_public_key`, превью публичного ключа (read-only), `push_timeout_seconds` (1–86400 с), кнопка `Generate SSH Key…`;
  - **Интерфейс и работа:** `graph_history_limit`, `auto_fetch_enabled`, `auto_fetch_interval_ms`, `worktree_refresh_interval_ms`, `graph_charset` (`unicode` / `ascii`), `theme` (переключение тёмной/светлой темы Textual).
- [x] Реализовать `tui/modals/ssh_key_modal.py`: ввод пути (по умолчанию `~/.ssh/git-py-cli-ed25519`) и комментария, вызов `utils/ssh.py::generate_ssh_key_pair`, вывод публичного ключа, немедленное сохранение сгенерированных путей в конфиг (даже при Cancel основного диалога Settings, как в `git-py`).
- [x] Написать тесты настроек, генерации SSH-ключа (изолированно во временном каталоге), `HistoryModal` и сквозного `Undo/Redo` (commit → Undo → Redo; checkout → Undo; branch create → Undo).

**Критерии готовности (DoD):**
- Все настройки валидируются, атомарно сохраняются и восстанавливаются при перезапуске; `Undo`/`Redo` безопасно откатывают поддерживаемые команды и не ломают последующие правки пользователя.

---

### Этап 9: Стабилизация, сквозная проверка и релиз `v0.1.0`
- [x] Провести регрессионный аудит всех исключённых областей: убедиться, что в проекте нет ссылок на `PySide6`, ИИ, редактор конфликтов и просмотр диффов (`tests/test_architecture_guards.py`).
- [x] Проверить адаптивность TUI в размерах терминала `80×24` и `140×40` (`tests/tui/test_layout_and_repo.py`).
- [x] Проверить отсутствие утечек файловых дескрипторов libgit2 на Windows (`test_clean_exit_releases_windows_pack_handles`).
- [x] Прогнать полный набор проверок:
  - `ruff check src/ tests/` — **All checks passed!**
  - `python -m pytest` — **635 passed, 1 skipped in 55.86s** (пропущен только POSIX-специфичный тест `core.filemode` на Windows; бенчмарк графа 5000 коммитов — `0.03s`).
- [x] Завершить `README.md` (установка, запуск, таблица горячих клавиш, системные требования) и обновить чек-листы во всех файлах `docs/`.

**Критерии готовности (DoD):**
- 100% зелёный CI и локальный прогон линтера + всех тестов; готов релиз `0.1.0`.

---

## 6. Риски и технические нюансы

| Риск | Влияние | Мера снижения |
| --- | --- | --- |
| Низкий контраст тёмных цветов `BRANCH_PALETTE` из `git-py` на чёрном фоне терминала | Линии графа плохо читаются | Сохранить `color_index` в `graph_v2.py` без изменений, но завести в `tui/theme.py` отдельную высококонтрастную палитру `TUI_BRANCH_PALETTE` для терминала + поддержку светлой темы |
| Разная ширина Unicode-символов и отсутствие шрифтов в старых терминалах Windows (`cmd.exe`) | «Поехавшие» столбцы графа | Фиксированная ширина ячейки 2 символа, режим `--ascii` и настройка `graph_charset`, тестирование ширины строк через `rich.cells.cell_len` |
| Блокировка pack-файлов libgit2 на Windows | Ошибки при repack / удалении / смене репо | Всегда вызывать `RepositoryManager.release_handles()` / `close()` в `finally` воркеров и при смене репозитория |
| Гонки потоков между Textual event loop и `pygit2` | Падения или устаревшее состояние UI | Единая очередь мутаций (`max_workers=1`), отдельный `RepositoryManager` на каждый поток, счётчик `_async_generation`, возврат коллбеков через `app.call_from_thread` |
| Конфликт `Ctrl+Z` / `Ctrl+Y` между текстовым полем ввода коммита и Git Undo | Случайный откат коммита при редактировании текста | Перехватывать `Ctrl+Z`/`Ctrl+Y` на уровне приложения только когда фокус не в `Input`/`TextArea` |
| Узкое окно терминала (80 колонок) | Обрезка сообщений коммитов и списка файлов | Адаптивный CSS + быстрые клавиши скрытия/показа боковых панелей (`[` / `]`) |
