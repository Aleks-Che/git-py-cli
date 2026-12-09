# План тестирования `git-py-cli`

## 1. Общие принципы и команды запуска
- Все тесты используют изолированные временные каталоги (`tmp_path` / `tempfile.TemporaryDirectory`) и реальные временные Git-репозитории (`pygit2.init_repository`).
- Сетевые сценарии (`clone`, `fetch`, `pull`, `push`) проверяются на локальном bare-репозитории или через моки без обращения к внешней сети.
- Тесты конфигурации и генерации SSH-ключей никогда не обращаются к реальному профилю пользователя (`~` / `%APPDATA%`); путь конфига и ключей всегда передаётся явно через `tmp_path`.
- Для TUI-тестов используется встроенный headless-инструмент `Textual` (`async with app.run_test(size=...) as pilot:`) — не требуются Qt, X11 или `QT_QPA_PLATFORM`.

Команды проверки:
```powershell
python -m ruff check src/ tests/
python -m pytest
```

---

## 2. Архитектурные тесты-гарды (`tests/test_architecture_guards.py`)
1. **Запрет фреймворков в нижних слоях:** AST-проверка всех файлов `core/`, `utils/`, `viewmodels/` — отсутствие импортов `PySide6`, `PyQt*`, `textual`, `rich`.
2. **Запрет Qt во всём проекте:** ни один файл в `src/git_py_cli/` не импортирует `PySide6`.
3. **Запрет исключённых подсистем:** отсутствие модулей ИИ, редактора конфликтов и парсера диффов.
4. **Освобождение дескрипторов Windows:** открытие репозитория, выполнение операций, закрытие `RepositoryManager` и удаление временного каталога без `PermissionError`.

---

## 3. Модульные тесты ядра (`tests/core/`)

Переносятся и адаптируются из `git-py/tests/core/` для включённых модулей:

| Набор тестов | Проверяемые сценарии |
| --- | --- |
| `test_repository.py` | `open`, `init`, `clone` (локальный bare), `close`/`release_handles`, `head_commit`, `branches` (включая tracking `ahead`/`behind`), `tags` (lightweight и annotated), `stash_list`, `get_status`, `get_history`, `get_all_history`, `count_all_history`, `get_commit`, `get_commit_changes` (root, regular, rename, delete) |
| `test_operations.py` | `stage_file`/`stage_files`/`unstage_file`/`unstage_files` (включая удалённые файлы, частичный staging и `index.read(force=True)`), `commit_changes` (подпись author == committer), создание/удаление/переименование/checkout веток, detached checkout, `cherry_pick`, `edit_commit_message`, `drop_commit`, `squash_commits`, `create_tag`/`delete_tag`, `discard_file`/`discard_changes`, `add_to_gitignore`, `delete_file_from_disk`, `add_remote`/`remove_remote`/`list_remotes`, `push`/`fetch`/`pull` с локальным bare |
| `test_merge_no_ff.py` | Fast-forward с `no_ff=False` и `no_ff=True`, SAFE checkout до merge-коммита, защита пересекающихся локальных правок, сохранение посторонних staged/unstaged файлов |
| `test_conflicts_abort.py` | Возникновение `MergeConflictError` / `RebaseConflictError`, `conflicting_paths`, `read_conflict_state` (собственный и внешний `git merge`/`rebase`/`revert`), успешный `abort_merge`, `abort_rebase`, `abort_revert` |
| `test_revert_commit.py` | `revert_commit` обычного, старого, root и merge-коммита (выбор `mainline`), коллизии с untracked/ignored (включая свёрнутый `__pycache__/`), linked worktree |
| `test_stash.py` | `stash_push` (все, untracked, staged, один файл), `stash_apply`, `stash_pop`, `stash_drop`, диагностика `StashSaveError` (имитация/реальная блокировка файла Windows) |
| `test_ssh_auth.py` | Формирование `GIT_SSH_COMMAND` с `IdentitiesOnly=yes` и экранированием пробелов, ошибка `AuthError` при несуществующем ключе, `push_timeout_seconds`, учёт `push_url` |
| `test_graph_v2.py` | Раскладка линейной/ветвящейся/merge/octopus истории, WIP и stash узлы, непрерывность цветов веток (`main`/`dev`/новые ветки на старом tip), `graph_to_dicts`, **производительность на 5000 коммитах (< 1 с)** |
| `test_worktree_status.py` | Чтение статуса через `--no-optional-locks` (без изменения индекса и при унаследованных `GIT_*`), linked worktrees (`read_other_worktree_changes`, `find_branch_worktree`) |
| `test_tracking.py` | `tracked_ignored_paths`, `snapshot_tracking`, `set_tracking` (включая вложенные `.gitignore`, `!`, `info/exclude`, защиту от частичного staging и смены HEAD) |
| `test_index_repair.py` | Исправление ложного `Modified` (CRLF/LF), сохранение staging, отказ при реальных изменениях и внешней блокировке `index.lock` |

---

## 4. Тесты утилит (`tests/utils/`)
- `test_events.py` — подписка, отписка, передача аргументов, порядок вызова, защита от повторной отписки.
- `test_task_runner.py` — `SyncTaskRunner` и `ThreadedTaskRunner`: последовательность очереди мутаций (`max_workers=1`), доставка результата и исключений через `dispatch_to_main`.
- `test_config.py` — загрузка отсутствующего/битого JSON, нормализация типов и диапазонов, сохранение неизвестных ключей, `default_config_path()` на разных ОС/переменных окружения, атомарная замена и конкурентная запись без `WinError 5`, `load_author_signature`.
- `test_ssh.py` — поиск `ssh-keygen`, успешная генерация `ed25519`-пары во временный каталог, отказ при отсутствии `ssh-keygen` или занятой директории.

---

## 5. Тесты ViewModels и `CommandProcessor` (`tests/viewmodels/`)

Выполняются без запуска TUI (как синхронно, так и с `ThreadedTaskRunner`):
- `test_commands.py` — выполнение, `undo()`, `redo()`, границы стека, лимит глубины, `is_noop=True` для `Push`/`Fetch`/`Repair`/`Abort*`, сохранение команды при ошибке отката, `snapshot()` и метки времени.
- `test_commit_panel_viewmodel.py` — разделение `staged_files_detailed` и `unstaged_files` (включая файл, присутствующий в обоих списках), `stage_file`/`unstage_file`, пакетные `stage_all`/`unstage_all`, `combined_commit_message`, сохранение черновика при `apply_status_data`.
- `test_branch_panel_viewmodel.py` — группировка веток, подавление `origin/HEAD` и совпадающих по SHA remote-веток, отображение разошедшихся remote-веток, теги, stash, remotes.
- `test_graph_viewmodel.py` — построение графа с WIP и stash, пагинация `load_more_commits`, поиск `search_commits`, `reveal_commit` за лимитом, кэш приоритетов веток, непрерывность цветов через полный workflow (`dev` → `redesign` → новые коммиты).
- `test_main_viewmodel.py` — открытие/закрытие/смена репозитория (сброс Undo/Redo и stale-результатов по `_async_generation`), `is_busy` re-entrancy guard, `reset_local_branch_to_remote`, `delete_file_from_disk`, сетевые операции (перечитывание SSH-ключа и таймаута из `config_path`), детект конфликта → `conflict_state_changed` → `abort_active_operation`.

---

## 6. Интеграционные тесты TUI (`tests/tui/`)

Используют `Textual` `App.run_test(size=...)` и `Pilot`:
- `test_smoke_and_layout.py` — запуск с путём к репозиторию и без него, переключение панелей `1`/`2`/`3`/`Tab`, адаптация на размерах `(80, 24)` и `(140, 40)`, модалка помощи `?`, чистый выход по `q`.
- `test_graph_renderer.py` — unit-тесты всех 13 `CellType`, двухцветные ячейки, `direction`, Unicode и `--ascii`, проверка `cell_len` для выравнивания столбцов.
- `test_graph_and_search.py` — отображение графа, выбор коммита → `CommitDetailPanel` (метаданные + список файлов, проверка отсутствия diff), поиск `/` и переход `n`/`N`, подгрузка истории.
- `test_commit_workflow.py` — изменение файла на диске → WIP в графе и `StatusPanel` → `Space` (stage) → ввод `Summary`/`Description` → `Ctrl+Enter` → новый коммит в графе, исчезновение WIP → `Ctrl+Z` (Undo коммита) → `Ctrl+Y` (Redo).
- `test_branches_and_tags.py` — `ReferencesPanel`, создание ветки (`b`), переключение (`Enter`), переименование, удаление, создание (`t`) и удаление тега, `merge` (`no_ff=True`), `rebase`, `cherry-pick`, `revert`.
- `test_conflict_banner.py` — провокация конфликта (merge и внешний `git merge`) → автоматическое появление `ConflictBanner` со списком файлов → отсутствие редактора конфликтов → нажатие `A` → `ConfirmModal` → подтверждение `Abort` → исчезновение баннера и чистое состояние репозитория.
- `test_remotes_and_stash.py` — `RemoteModal` (add/remove), `RepoModal` (`Open`/`Init`/`Clone` локального bare), `f`/`p`/`P` (Fetch/Pull/Push), цикл `Stash` (`s` push, `S` pop, apply, drop).
- `test_settings_and_history.py` — `SettingsModal` (автор, SSH-ключ, генерация через `SshKeyModal`, переключение `unicode`/`ascii`, сохранение и перезапуск), `HistoryModal` (`H`).

---

## 7. Целевые показатели производительности
- Построение графа `core.graph_v2.build_graph` для синтетического репозитория из **5 000 коммитов** (с ветвлениями, merge и WIP): **`< 1.0 с`** (ориентир `git-py`: ~20–30 мс).
- Первичный рендер видимой области `GraphPanel` в терминале `140×40` для 500–5 000 коммитов: **`< 0.2 с`**.
- Опрос статуса рабочей копии не блокирует ввод с клавиатуры в TUI (выполняется в фоновом потоке через `--no-optional-locks`).
