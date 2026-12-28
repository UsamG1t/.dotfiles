"""Удержание от сна и наблюдение за локальными задачами Codex. Без чтения переписок."""

import json
from contextlib import closing
import math
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time


MANUAL_UNIT = 'keep-awake.service'
AUTO_UNIT = 'keep-awake-codex.service'
IDLE_UNIT = 'keep-awake-idle-suspend.service'
AUTO_WHO = 'Keep Awake (Codex)'
MANUAL_WHO = 'Keep Awake (manual)'
INHIBIT = 'sleep:handle-lid-switch'


def runtime_dir():
    directory = Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')) / 'keep-awake'
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_uid != os.getuid():
        raise RuntimeError(f'Небезопасный каталог: {directory}')
    directory.chmod(0o700)
    return directory


def write_status(value):
    directory = runtime_dir()
    fd, temporary = tempfile.mkstemp(prefix='.codex-', dir=directory)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.write('\n')
        os.replace(temporary, directory / 'codex.json')
    finally:
        Path(temporary).unlink(missing_ok=True)


class CodexActivity:
    """Только статусы из read-only SQLite + владельцы writer-lock файлов в /proc.

    Просто запущенный Codex не считается работой. Файлы истории/промптов не читаются.
    Проверка владельца исключает записи от погибших процессов; учитывается последний
    turn каждой задачи и время запуска процесса, чтобы не подхватывать старые turn.
    """

    def __init__(self, home=None, proc=Path('/proc')):
        self.home = Path(home or os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))).expanduser().resolve()
        self.proc = Path(proc)
        self.uid = os.getuid()
        self.hertz = os.sysconf('SC_CLK_TCK')
        self.boot = next(int(line.split()[1]) for line in (self.proc / 'stat').read_text().splitlines() if line.startswith('btime '))

    def owners(self):
        result = {}
        lock_directory = self.home / 'thread-writer-locks'
        for process in self.proc.iterdir():
            if not process.name.isdecimal():
                continue
            try:
                if process.stat().st_uid != self.uid or (process / 'comm').read_text().strip() != 'codex':
                    continue
                fields = (process / 'stat').read_text().rsplit(')', 1)[1].split()
                started = math.floor(self.boot + int(fields[19]) / self.hertz)
                for descriptor in (process / 'fd').iterdir():
                    try:
                        target = descriptor.readlink()
                        if target.parent == lock_directory and target.suffix == '.lock' and not target.name.startswith('.'):
                            thread = target.stem
                            result[thread] = min(started, result.get(thread, started))
                    except (OSError, ValueError):
                        continue
            except (OSError, ValueError, IndexError):
                continue
        return result

    def active_threads(self):
        owners = self.owners()
        if not owners:
            return []
        database = self.home / 'thread_history_1.sqlite'
        if not database.is_file():
            raise RuntimeError('Нет базы статусов Codex; используйте keep-awake on')
        # Не создаём БД и не меняем настройки, историю или состояние задач Codex.
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=1)) as connection:
            connection.execute('PRAGMA query_only=ON')
            rows = connection.execute("""
                SELECT current.thread_id, current.started_at
                FROM thread_turns AS current
                WHERE current.status = 'inProgress'
                  AND NOT EXISTS (
                    SELECT 1 FROM thread_turns AS newer
                    WHERE newer.thread_id = current.thread_id
                      AND newer.rollout_ordinal > current.rollout_ordinal
                  )
            """)
            return [thread for thread, started in rows
                    if thread in owners and started is not None and started >= owners[thread]]


class Inhibitor:
    def __init__(self):
        self.process = None

    def running(self):
        return self.process is not None and self.process.poll() is None

    def start(self):
        if self.running():
            return
        self.stop()
        self.process = subprocess.Popen([
            '/usr/bin/systemd-inhibit', '--no-ask-password', f'--what={INHIBIT}',
            f'--who={AUTO_WHO}', '--why=Codex выполняет локальные задачи', '--mode=block',
            '/usr/bin/sleep', 'infinity',
        ], stdin=subprocess.DEVNULL, start_new_session=True)

    def stop(self):
        if self.process is None:
            return
        # Inhibit запускает sleep дочерним процессом. Завершаем только свою группу,
        # иначе дочерний sleep мог бы продолжить держать файловый дескриптор запрета.
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait(timeout=3)
        self.process = None


class Controller:
    def __init__(self, inhibitor, grace=15, clock=time.monotonic):
        self.inhibitor, self.grace, self.clock = inhibitor, grace, clock
        self.idle_since = None

    def update(self, active):
        if active:
            self.idle_since = None
            self.inhibitor.start()
        elif active is not None:
            if self.idle_since is None:
                self.idle_since = self.clock()
            if self.clock() - self.idle_since >= self.grace:
                self.inhibitor.stop()
        # При ошибке чтения сохраняем уже взятую защиту до следующей успешной проверки.


def watch(interval=2, grace=15):
    activity, inhibitor = CodexActivity(), Inhibitor()
    controller = Controller(inhibitor, grace)
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    previous = None
    try:
        while not stop.is_set():
            error, active = None, None
            try:
                active = len(activity.active_threads())
            except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError) as failure:
                error = f'Не удалось проверить Codex: {failure}. Ручной режим: keep-awake on'
            controller.update(active)
            state = {'active_tasks': active, 'holding': inhibitor.running(), 'error': error}
            if state != previous:
                print(json.dumps(state, ensure_ascii=False), flush=True)
                previous = state.copy()
            write_status({**state, 'checked_at': time.time()})
            stop.wait(interval)
    finally:
        inhibitor.stop()
        (runtime_dir() / 'codex.json').unlink(missing_ok=True)


def sleep_blockers():
    result = subprocess.run(['/usr/bin/systemd-inhibit', '--list', '--json=short', '--no-pager'],
                            capture_output=True, text=True, check=True, timeout=5)
    return [entry for entry in json.loads(result.stdout)
            if entry['mode'] in ('block', 'block-weak') and 'sleep' in entry['what'].split(':')]


def idle_owners():
    """Запоминаем конкретный hypridle: gui-off/перезапуск GUI отменит ожидание сна."""
    result = {}
    for process in Path('/proc').iterdir():
        if not process.name.isdecimal():
            continue
        try:
            if process.stat().st_uid == os.getuid() and (process / 'comm').read_text().strip() == 'hypridle':
                result[process / 'stat'] = (process / 'stat').read_text().rsplit(')', 1)[1].split()[19]
        except (OSError, IndexError):
            continue
    return result


def still_running(owners):
    for source, started in owners.items():
        try:
            fields = source.read_text().rsplit(')', 1)[1].split()
            if fields[0] not in ('Z', 'X') and fields[19] == started:
                return True
        except (OSError, IndexError):
            pass
    return False


def idle_suspend(interval=2):
    # Hypridle запускает эту службу только после своего 15-минутного таймаута,
    # а при любом возобновлении ввода останавливает её. Экран/блокировка не меняются.
    owners = idle_owners()
    while still_running(owners):
        if not sleep_blockers():
            subprocess.run(['/usr/bin/systemctl', 'suspend'], check=True)
            return
        time.sleep(interval)


def unit_state(name):
    result = subprocess.run(['/usr/bin/systemctl', '--user', 'is-active', name],
                            capture_output=True, text=True, timeout=5)
    return result.stdout.strip() or 'unknown'


def wait_for_automatic(since, timeout=6):
    """При переходе on → auto сначала готовим автоматику, затем снимаем ручную защиту."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            state = json.loads((runtime_dir() / 'codex.json').read_text())
        except (OSError, ValueError):
            state = {}
        if state.get('checked_at', 0) >= since:
            if state.get('error'):
                raise RuntimeError(state['error'])
            if state.get('active_tasks') == 0:
                return
            if state.get('active_tasks') and any(entry['who'] == AUTO_WHO and entry['uid'] == os.getuid() for entry in sleep_blockers()):
                return
        time.sleep(.1)
    raise RuntimeError('Наблюдатель Codex не подтвердил готовность; проверьте keep-awake status')


def status():
    manual, automatic = unit_state(MANUAL_UNIT), unit_state(AUTO_UNIT)
    print(f'Ручной режим: {manual}\nАвтоматика Codex: {automatic}')
    own = [entry for entry in sleep_blockers() if entry['who'] in (MANUAL_WHO, AUTO_WHO) and entry['uid'] == os.getuid()]
    print('Запрет сна: ' + ('включён' if own else 'выключен'))
    if automatic == 'active':
        try:
            state = json.loads((runtime_dir() / 'codex.json').read_text())
            print('Активных задач Codex: ' + str(state['active_tasks']))
            if state.get('error'):
                print(state['error'])
        except (OSError, ValueError, KeyError):
            print('Наблюдатель запускается; состояние ещё не получено')
