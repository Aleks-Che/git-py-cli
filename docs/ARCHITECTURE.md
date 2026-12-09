# Архитектура `git-py-cli`

`git-py-cli` — кроссплатформенный консольный TUI Git-клиент на Python, построенный на базе чистого Git-ядра из `git-py` с заменой Qt-интерфейса (`PySide6`) на `Textual` + `Rich`.

## 1. Общие принципы
- **Язык:** Python 3.10+.
- **Интерфейс:** полноэкранный терминальный UI (TUI) на `Textual` + `Rich`.
- **Работа с Git:** `pygit2` (libgit2) + системный `git` CLI для чтения статуса (`--no-optional-locks`), `rebase`, SSH-транспорта, `revert --mainline` и ремонта метаданных индекса.
- **Архитектурный паттерн:** MVVM (Model–View–ViewModel) + Command (`CommandProcessor` для Undo/Redo в рамках сессии).
- **Строгая изоляция фреймворка:** ни `core/`, ни `utils/`, ни `viewmodels/` не зависят от `Textual` или `PySide6`.
- **Минимализм по составу:** исключены ИИ-подсистемы, редактор разрешения конфликтов и просмотр/парсинг диффов.

---

## 2. Слои приложения (снизу вверх)

```text
┌────────────────────────────────────────────────────────────────────┐
│  tui/  (Textual App, Widgets, Modals, Rich Graph Renderer, CSS)   │
│        Пассивное отображение + горячие клавиши + ввод пользователя │
└───────────────────────────────┬────────────────────────────────────┘
                                │ verb-методы / подписка на Event
┌───────────────────────────────▼────────────────────────────────────┐
│  viewmodels/  (MainViewModel, Graph/Commit/Branch VM, Commands)    │
│               Чистый Python + utils/events + utils/task_runner     │
└───────────────────────────────┬────────────────────────────────────┘
                                │ доменные вызовы / GitError
┌───────────────────────────────▼────────────────────────────────────┐
│  core/  (RepositoryManager, operations, graph_v2, status, models)  │
│         Чистый Python + pygit2 + git CLI                           │
└────────────────────────────────────────────────────────────────────┘
```

### 2.1. Слой `core/` (Git Service)
Полностью независим от интерфейса. Возвращает только отвязанные от libgit2 dataclass-модели (`CommitInfo`, `BranchInfo`, `TagInfo`, `StashInfo`, `FileChange`, `RemoteInfo`) и оборачивает ошибки `pygit2`/`subprocess` в доменные исключения из `core/exceptions.py`.

Модули:
- `core/exceptions.py` — `GitError`, `RepositoryNotFoundError`, `InvalidRefError`, `DirtyWorkTreeError`, `MergeConflictError`, `RebaseConflictError`, `AuthError`, `NetworkError`, `GitNotInstalledError`, `StashSaveError`.
- `core/models.py` — сериализуемые структуры данных без ссылок на объекты `pygit2`.
- `core/status.py` — чтение статуса рабочей копии через `git --no-optional-locks status --porcelain=v1 -z`.
- `core/repository.py` — `RepositoryManager`: `open`, `init`, `clone`, `release_handles`, `close`, чтение веток/тегов/stash/истории/списка файлов коммита (`get_commit_changes`).
- `core/operations.py` — операции: `stage_file`/`unstage_file` (и пакетные варианты), `commit_changes`, ветки, `checkout`, `merge_branch`, `rebase_branch`, `cherry_pick`, `revert_commit`, `drop_commit`, `edit_commit_message`, `squash_commits`, `reset`, `stash_*`, `push`/`pull`/`fetch`, `add_remote`/`remove_remote`/`list_remotes`, `create_tag`/`delete_tag`, `discard_*`, `add_to_gitignore`, `delete_file_from_disk`, диагностика и отмена конфликтов (`conflicting_paths`, `abort_merge`, `abort_rebase`, `abort_revert`).
- `core/graph_v2.py` — однопроходный алгоритм раскладки DAG по ячейкам (`CellType`, `CellInfo`, `GraphLayout`, `ColorAssigner`).
- `core/worktree_status.py` — read-only снимки worktree, обнаружение соседних worktree и состояния незавершённых операций (`read_conflict_state`).
- `core/tracking.py` — безопасное снятие отслеживания с игнорируемых файлов.
- `core/index_repair.py` — безопасное обновление устаревших метаданных индекса на изолированной копии под `index.lock`.

### 2.2. Слой `utils/` (Инфраструктура без UI)
- `utils/events.py` — лёгкий типизированный механизм `Event` (аналог Qt `Signal` на чистом Python).
- `utils/task_runner.py` — абстракция выполнения фоновых задач:
  - `SyncTaskRunner` — синхронное выполнение (по умолчанию в unit-тестах);
  - `ThreadedTaskRunner` — выделенный однопоточный пул (`max_workers=1`) для мутирующих операций (исключает гонки Git-индекса) и отдельный пул для фоновых чтений, с коллбеком доставки результата в главный поток TUI (`dispatch_to_main`).
- `utils/config.py` — загрузка, валидация и атомарное сохранение JSON-конфига (`default_config_path()` без Qt, защита от `WinError 5` через `Lock`, сохранение неизвестных ключей).
- `utils/ssh.py` — поиск `ssh-keygen`, генерация `ed25519`-пары ключей и чтение публичного ключа.

### 2.3. Слой `viewmodels/` (Логика приложения)
Хранит состояние приложения, управляет стеком Undo/Redo и фоновыми задачами. Не импортирует `Textual` и не работает напрямую с `pygit2`.

- `viewmodels/commands.py` — абстрактный `GitCommand`, центральный `CommandProcessor` (стеки Undo/Redo, `snapshot()`, метки времени, лимит глубины) и набор конкретных команд.
- `viewmodels/main_viewmodel.py` — главный диспетчер: владеет `RepositoryManager`, `CommandProcessor`, дочерними ViewModel; управляет `is_busy`, счётчиком `_async_generation` (отбрасывание устаревших ответов после смены репозитория), состоянием конфликта (`conflict_state_changed`) и всеми verb-методами операций.
- `viewmodels/graph_viewmodel.py` — подготовка данных графа (история + WIP + stash + соседние worktree), пагинация (`load_more_commits`), полноисторический поиск (`search_commits`), `reveal_commit`, кэш приоритетов веток.
- `viewmodels/commit_panel_viewmodel.py` — списки `unstaged_files` и `staged_files_detailed`, вызовы staging/unstaging, черновики `commit_summary` и `commit_description`.
- `viewmodels/branch_panel_viewmodel.py` — снимок локальных/удалённых веток (с подавлением дублей `origin/<name>` на том же SHA и `origin/HEAD`), тегов, stash и remotes.

### 2.4. Слой `tui/` (Представление на Textual + Rich)
Пассивный слой: подписывается на события ViewModel, перерисовывает виджеты и транслирует действия пользователя в verb-методы `MainViewModel`.

#### Макет экрана

```text
┌─ HeaderBar: repo | branch ↑ahead ↓behind | [spinner / status] ───────────────┐
│ ConflictBanner (показывается только при конфликте): операция, файлы, [Abort] │
├──────────────────┬───────────────────────────────────────┬───────────────────┤
│ [1] References   │ [2] Commit Graph    [/ Search bar]    │ [3] Right Panel   │
│  ▼ Local         │  ○  WIP (3 changes)                   │  Режим A (WIP):   │
│    * main ↑1     │  ◉  [main] feat: add tui       a1b2c  │   Unstaged (2)    │
│      dev         │  │ ╭─ [dev] fix: status        d3e4f  │   Staged (1)      │
│  ▼ Remote        │  ├─╯  merge dev into main      9f8e7  │   Summary / Desc  │
│  ▼ Tags          │  ●    initial commit           1a2b3  │   [Commit]        │
│  ▼ Stashes       │                                       │  Режим B (Commit):│
│  ▼ Remotes       │                                       │   SHA/Author/Date │
│                  │                                       │   Message         │
│                  │                                       │   Changed files   │
├──────────────────┴───────────────────────────────────────┴───────────────────┤
│ Footer: ключевые горячие клавиши контекста + ?:Help                          │
└──────────────────────────────────────────────────────────────────────────────┘
```

#### Адаптивность
- При ширине `≥ 110` колонок отображаются все 3 колонки одновременно.
- При ширине `< 110` колонок (включая `80×24`) боковые панели можно сворачивать/разворачивать клавишами `[` / `]` или переключать фокусом `1` / `2` / `3`, сохраняя полную читаемость графа и списка файлов.

#### Рендеринг графа (`tui/graph_renderer.py`)
Модуль переводит массив `CellInfo` из `core/graph_v2.py` в `rich.text.Text` без изменения алгоритма раскладки:
- Каждая ячейка занимает ровно **2 колонки терминала** (проверяется через `cell_len`).
- Базовый режим — Unicode box-drawing (`│`, `●`, `◉`, `○`, `◆`, `╭`, `╮`, `╰`, `╯`, `─`, `┼`, `├`, `┤`, `┴`), резервный режим `--ascii` (`|`, `*`, `@`, `+`, `/`, `\`, `-`).
- Двухцветные ячейки (`HORIZONTAL_PIPE`, `CROSS`, relay-split `BRANCH_LEFT`) окрашиваются с учётом `color_index`, `pipe_color_index` и `direction`.
- Индексы цветов `0..40` отображаются через высококонтрастную палитру `TUI_BRANCH_PALETTE` в `tui/theme.py`, адаптированную под тёмный и светлый фоны терминала.

#### Модальные экраны (`tui/modals/`)
- `ActionMenuModal` (`m`) — контекстное меню для выделенного элемента (ветка, коммит, файл, stash, тег, remote).
- `ConfirmModal` — подтверждение деструктивных действий (по умолчанию активна `Cancel`/`No`).
- `InputModal` — ввод имени ветки, тега, сообщения stash, нового сообщения коммита.
- `RepoModal` (`o`) — открытие репозитория, выбор из `recent_repos`, `Init`, `Clone`.
- `RemoteModal` — список, добавление и удаление remote-репозиториев.
- `SettingsModal` (`,`) — профиль автора, пути SSH-ключей, `push_timeout_seconds`, `auto_fetch`, лимит графа, кодировка графа (`unicode`/`ascii`), тема.
- `SshKeyModal` — генерация `ed25519`-ключа и просмотр публичного ключа.
- `HistoryModal` (`H`) — журнал команд `CommandProcessor` с отметкой Undo/Redo.
- `HelpModal` (`?`) — полная карта горячих клавиш.

---

## 3. Поток данных и обработка конфликтов

### Основной цикл мутации
```text
Клавиша / Модалка (tui)
  → MainViewModel.<verb>()
    → TaskRunner (очередь мутаций, отдельный RepositoryManager)
      → GitCommand.execute() → core.operations
    → возврат в главный поток (call_from_thread)
      → CommandProcessor.record_success() / record_failure()
      → обновление ViewModel → Event → перерисовка виджетов TUI
```

### Поток при конфликте (без редактора конфликтов)
```text
Merge / Rebase / Revert / Cherry-pick
  → MergeConflictError / RebaseConflictError (или внешний конфликт из read_conflict_state)
    → MainViewModel публикует conflict_state_changed(state)
      → ConflictBanner показывает тип операции и список файлов + [A: Abort]
        → Пользователь либо разрешает конфликт во внешнем инструменте,
          либо нажимает Abort → ConfirmModal → Abort*Command → чистое состояние
```

---

## 4. Конфигурация

Файл настроек хранится в формате JSON по пути `default_config_path()`:
- Windows: `%APPDATA%\git-py-cli\config.json`
- Linux: `$XDG_CONFIG_HOME/git-py-cli/config.json` или `~/.config/git-py-cli/config.json`
- macOS: `~/Library/Application Support/git-py-cli/config.json`
- Переопределение: CLI-флаг `--config <path>` или переменная `GIT_PY_CLI_CONFIG`.

Основные ключи конфига:
- `author_name`, `author_email`, `use_default_git_credentials`
- `ssh_private_key`, `ssh_public_key`, `push_timeout_seconds`
- `recent_repos`, `active_repo`
- `graph_history_limit`, `graph_charset` (`"unicode"` | `"ascii"`), `theme`
- `auto_fetch_enabled`, `auto_fetch_interval_ms`, `worktree_refresh_interval_ms`
- `command_processor_history_size`, `discard_file_max_backup_bytes`
