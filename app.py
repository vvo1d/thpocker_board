from flask import Flask, abort, flash, jsonify, redirect, render_template, request, session, url_for
import json
import re
import time
import colorsys
from functools import lru_cache, wraps
from itertools import count
from pathlib import Path
from datetime import datetime, timedelta, timezone
import threading
import os
import secrets
import shutil
import tempfile
import logging
from logging.handlers import RotatingFileHandler
import sys

# Настройка логирования

class TLSFilter(logging.Filter):
    def filter(self, record):
        return 'Bad request version' not in record.getMessage() and \
               'Bad HTTP/0.9 request' not in record.getMessage()

rotating_handler = RotatingFileHandler(
    'logs/tournament.log', 
    maxBytes= 10 * 1024 * 1024,  # 10 МБ - размер, при превышении ротируется
    backupCount = 5  # Хранить до 5 старых файлов, старые удаляются автоматически
)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout),
        rotating_handler
    ]
)

tls_filter = TLSFilter()
for handler in logging.root.handlers:
    handler.addFilter(tls_filter)

app = Flask(__name__)
app.secret_key = 'super_secret_key'  # Change to a real secret

# Hardcoded admin password (change it)
ADMIN_PASSWORD = 'admin123'

# Часовой пояс (смещение в часах от UTC)
TIMEZONE_OFFSET = 4  # UTC+4 для Саратова

# Старый турнир остаётся доступен по прежним адресам.
DATA_FILE = Path('tournament.json')
TOURNAMENTS_DIR = Path('tournaments')
TOURNAMENT_ID_RE = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')
LEGACY_ID_RE = re.compile(r'[0-9a-f]{32}')
MAX_TOURNAMENT_ID_LENGTH = 30
DATE_FIELDS = ('start_time', 'next_start_time')
state_lock = threading.Lock()

def utcnow():
    """Текущее время UTC без tzinfo — в таком виде даты хранятся в tournament.json"""
    return datetime.now(timezone.utc).replace(tzinfo=None)

TOURNAMENT_DEFAULTS = {
    'name': 'Основной турнир',
    'start_time': None,  # datetime ISO string
    'current_index': 0,
    'remaining_time': 0,  # seconds
    'paused': False,
    'players': 0,
    'max_players': 0,
    'chips_in_play': 0,
    'starting_stack': 10000,
    'rebuy_stack': 10000,
    'double_rebuy_stack': 20000,
    'addon_chips': 100000,
    'rebuys_count': 0,
    'double_rebuys_count': 0,
    'addons_count': 0,
    'finished': False,
    'next_start_time': None,
    'auto_switch_count': 0,
    'theme': None,  # {'accent': '#rrggbb', 'background': '#rrggbb'}, None = DEFAULT_THEME
}

# ── Цветовая тема ─────────────────────────────────────────────────────
# В админке выбираются два цвета — акцент и фон, остальная палитра
# (оттенки акцента, свечение, рамки, цвет текста) выводится из них.
THEME_PRESETS = {
    'red':    {'name': 'Красный',    'accent': '#cc0000', 'background': '#111111'},
    'blue':   {'name': 'Синий',      'accent': '#1e6fff', 'background': '#0e1117'},
    'green':  {'name': 'Зелёный',    'accent': '#12b76a', 'background': '#0d1210'},
    'gold':   {'name': 'Золото',     'accent': '#d4a017', 'background': '#12100c'},
    'purple': {'name': 'Фиолетовый', 'accent': '#8b5cf6', 'background': '#110f17'},
    'teal':   {'name': 'Бирюзовый',  'accent': '#14b8a6', 'background': '#0c1213'},
    'orange': {'name': 'Оранжевый',  'accent': '#f97316', 'background': '#120f0c'},
    'pink':   {'name': 'Розовый',    'accent': '#ec4899', 'background': '#140e12'},
    'light':  {'name': 'Светлая',    'accent': '#cc0000', 'background': '#f2f2f2'},
}
DEFAULT_THEME = {'accent': THEME_PRESETS['red']['accent'], 'background': THEME_PRESETS['red']['background']}
HEX_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}$')

def _rgb(hex_color):
    return tuple(int(hex_color[i:i + 2], 16) for i in (1, 3, 5))

def _hex(rgb):
    return '#%02x%02x%02x' % tuple(max(0, min(255, round(c))) for c in rgb)

def _mix(a, b, weight):
    """weight — доля цвета a"""
    return tuple(x * weight + y * (1 - weight) for x, y in zip(a, b))

def _luminance(rgb):
    def channel(c):
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (channel(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b

def _lighten(rgb, amount):
    h, l, s = colorsys.rgb_to_hls(*(c / 255 for c in rgb))
    l = max(0.0, min(1.0, l + amount))
    return tuple(c * 255 for c in colorsys.hls_to_rgb(h, l, s))

def _rgb_list(rgb):
    return ', '.join(str(max(0, min(255, round(c)))) for c in rgb)

def current_theme(tournament_data):
    theme = tournament_data.get('theme') or {}
    accent = theme.get('accent', '')
    background = theme.get('background', '')
    if HEX_COLOR_RE.match(accent) and HEX_COLOR_RE.match(background):
        return {'accent': accent.lower(), 'background': background.lower()}
    return dict(DEFAULT_THEME)

@lru_cache(maxsize=32)
def theme_vars(accent, background):
    """CSS-переменные палитры для пары цветов (акцент, фон)"""
    a, bg = _rgb(accent), _rgb(background)
    dark = _luminance(bg) < 0.35
    text = (255, 255, 255) if dark else (17, 17, 17)
    page = _mix(bg, (0, 0, 0), 0.6 if dark else 0.94)
    bright = _lighten(a, 0.12 if dark else -0.08)
    return {
        '--accent': _hex(a),
        '--accent-rgb': _rgb_list(a),
        '--accent-hover': _hex(_lighten(a, 0.06 if dark else -0.06)),
        '--accent-bright': _hex(bright),
        '--accent-bright-rgb': _rgb_list(bright),
        '--accent-soft': _hex(_mix(a, page, 0.4)),
        '--accent-dim': _hex(_mix(a, page, 0.25)),
        '--accent-faint': _hex(_mix(a, page, 0.12)),
        '--accent-tint': _hex(_mix(a, page, 0.06)),
        # на ярких акцентах (золото, зелёный) тёмный текст читается лучше белого
        '--on-accent': '#ffffff' if _luminance(a) < 0.3 else '#111111',
        '--bg-page': _hex(page),
        '--bg-surface': _hex(bg),
        '--bg-inset': _hex(_mix(bg, page, 0.5)),
        '--bg-raised': _hex(_mix(text, bg, 0.05)),
        '--border': _hex(_mix(text, bg, 0.09)),
        '--border-strong': _hex(_mix(text, bg, 0.18)),
        '--text': _hex(text),
        '--text-rgb': _rgb_list(text),
        '--text-muted': _hex(_mix(text, bg, 0.65)),
        '--text-dim': _hex(_mix(text, bg, 0.38)),
        '--color-scheme': 'dark' if dark else 'light',
    }

def current_theme_vars(tournament_data):
    theme = current_theme(tournament_data)
    return theme_vars(theme['accent'], theme['background'])

def recalculate_chips(tournament_data):
    """Пересчитывает chips_in_play на основе max_players, ребаев и аддонов"""
    tournament_data['chips_in_play'] = (
        tournament_data['max_players'] * tournament_data['starting_stack']
        + tournament_data['rebuys_count'] * tournament_data['rebuy_stack']
        + tournament_data['double_rebuys_count'] * tournament_data['double_rebuy_stack']
        + tournament_data['addons_count'] * tournament_data['addon_chips']
    )


def new_tournament():
    return {**TOURNAMENT_DEFAULTS, 'levels': []}


def tournament_file(tournament_id):
    if tournament_id is None:
        return DATA_FILE
    return legacy_files.get(tournament_id, TOURNAMENTS_DIR / f'{tournament_id}.json')


def valid_tournament_id(tournament_id):
    return (len(tournament_id) <= MAX_TOURNAMENT_ID_LENGTH
            and TOURNAMENT_ID_RE.fullmatch(tournament_id) is not None)


def tournament_id_taken(tournament_id):
    return tournament_id in tournaments or tournament_file(tournament_id).exists()


def next_tournament_id():
    return next(identifier for identifier in map(str, count(1)) if not tournament_id_taken(identifier))


def save_data(tournament_id, tournament_data):
    """Сохраняет состояние атомарно. Вызывается под state_lock."""
    path = tournament_file(tournament_id)
    data = tournament_data.copy()
    for field in DATE_FIELDS:
        data[field] = data[field].isoformat(timespec='seconds') if data[field] else None

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix='.tournament-', suffix='.tmp', delete=False) as f:
            tmp_path = Path(f.name)
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        tmp_path.replace(path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()
    tournaments[tournament_id] = tournament_data


def load_data(path):
    try:
        with path.open(encoding='utf-8') as f:
            data = json.load(f)
        for field in DATE_FIELDS:
            try:
                value = data.get(field)
                data[field] = datetime.strptime(value, '%Y-%m-%dT%H:%M:%S') if value else None
            except (ValueError, TypeError):
                data[field] = None
                logging.warning("Invalid %s in %s", field, path)

        # Старые файлы могли не содержать этих настроек.
        data.setdefault('rebuy_stack', 40000)
        data.setdefault('double_rebuy_stack', data['rebuy_stack'] * 2)
        data = {**new_tournament(), **data}
        data['current_index'] = min(max(data['current_index'], 0), max(len(data['levels']) - 1, 0))
        data['max_players'] = max(data['max_players'], data['players'])
        recalculate_chips(data)
        return data
    except Exception:
        logging.exception("Error loading %s", path)
        backup = f"{path}.corrupted-{datetime.now():%Y%m%d-%H%M%S}"
        try:
            shutil.copy2(path, backup)
        except OSError:
            logging.exception("Cannot back up %s", path)
        return None


tournaments = {None: (load_data(DATA_FILE) if DATA_FILE.exists() else None) or new_tournament()}
legacy_files = {}
legacy_aliases = {}
legacy_data = []
for path in sorted(TOURNAMENTS_DIR.glob('*.json')):
    if valid_tournament_id(path.stem) or LEGACY_ID_RE.fullmatch(path.stem):
        data = load_data(path)
        if data is not None:
            if LEGACY_ID_RE.fullmatch(path.stem):
                legacy_data.append((path, data))
            else:
                tournaments[path.stem] = data

# Сначала занимаем уже сохранённые адреса, затем выдаём номера старым UUID.
for path, data in legacy_data:
    identifier = data.get('slug', '')
    if isinstance(identifier, str) and valid_tournament_id(identifier) and not tournament_id_taken(identifier):
        tournaments[identifier] = data
        legacy_aliases[path.stem] = identifier
        legacy_files[identifier] = path

for path, data in legacy_data:
    if path.stem not in legacy_aliases:
        identifier = next_tournament_id()
        data['slug'] = identifier
        tournaments[identifier] = data
        legacy_aliases[path.stem] = identifier
        legacy_files[identifier] = path

# Токен привязан к конкретному турниру, даже если его адрес затем используется снова.
tournament_delete_tokens = {
    identifier: secrets.token_urlsafe(32) for identifier in tournaments if identifier is not None
}


def tournament_entries():
    """Возвращает список турниров под state_lock."""
    entries = [(identifier, data['name']) for identifier, data in tournaments.items()]
    entries[1:] = sorted(entries[1:], key=lambda entry: entry[1].casefold())
    return entries


def with_tournament(view):
    """Держит состояние согласованным между запросами и потоком таймера."""
    @wraps(view)
    def scoped_view(tournament_id=None):
        with state_lock:
            tournament_id = legacy_aliases.get(tournament_id, tournament_id)
            if tournament_id not in tournaments:
                abort(404)
            return view(tournament_id, tournaments[tournament_id])
    return scoped_view


# Server-side timer thread
def finish_level(tournament_data):
    """Текущий уровень закончился: переходим к следующему или останавливаемся на последнем"""
    current_index = tournament_data['current_index']
    levels = tournament_data['levels']

    logging.info(f"Level ended: {current_index}")

    # Если это был последний уровень (или структуры нет), оставляем на паузе
    if current_index >= len(levels) - 1:
        tournament_data['remaining_time'] = 0
        tournament_data['paused'] = True
        logging.info("Tournament ended")
        return

    current = levels[current_index]

    # Автоматически переходим к следующему уровню
    tournament_data['auto_switch_count'] += 1
    tournament_data['current_index'] += 1
    next_level = levels[tournament_data['current_index']]
    tournament_data['remaining_time'] = next_level['duration'] * 60

    logging.info(f"Moving to next level: {tournament_data['current_index']}")

    # Если закончился обычный уровень и начинается перерыв,
    # или закончился перерыв и начинается обычный уровень,
    # ставим на паузу для подтверждения админом
    if current['type'] != next_level['type']:
        tournament_data['paused'] = True
        logging.info("Paused for level type change")

def waiting_for_start(tournament_data):
    return bool(tournament_data['next_start_time'] and (
        tournament_data['finished'] or not tournament_data['start_time']))


def timer_running(tournament_data, now):
    start_time = tournament_data['start_time']
    return bool(start_time and start_time <= now
                and not tournament_data['paused'] and not tournament_data['finished'])


def restart_if_due(tournament_id, tournament_data, now):
    if not waiting_for_start(tournament_data) or tournament_data['next_start_time'] > now:
        return tournament_data

    data = tournament_data.copy()
    data['finished'] = False
    data['next_start_time'] = None
    if data['levels']:
        data['start_time'] = now
        data['current_index'] = 0
        data['remaining_time'] = data['levels'][0]['duration'] * 60
        data['paused'] = True
    save_data(tournament_id, data)
    return data


def tick_tournaments(now):
    with state_lock:
        for tournament_id, tournament_data in tournaments.items():
            try:
                data = restart_if_due(tournament_id, tournament_data, now)
                if timer_running(data, now):
                    data = data.copy()
                    data['remaining_time'] -= 1
                    if data['remaining_time'] <= 0:
                        finish_level(data)
                    save_data(tournament_id, data)
            except Exception:
                logging.exception("Error ticking tournament %s", tournament_id or DATA_FILE)


def timer_thread():
    logging.info("Timer thread started")
    # monotonic не зависит от перевода системных часов.
    next_tick = time.monotonic()
    while True:
        tick_tournaments(utcnow())
        next_tick += 1
        time.sleep(max(0, next_tick - time.monotonic()))


def is_reloader_parent():
    """python app.py с debug=True: Werkzeug-reloader запускает модуль дважды —
    в процессе-наблюдателе и в дочернем, который обслуживает запросы. Таймер
    в наблюдателе тикал бы по своей копии состояния и каждую секунду
    перезаписывал tournament.json, затирая действия из админки."""
    return __name__ == '__main__' and os.environ.get('WERKZEUG_RUN_MAIN') != 'true'

if not is_reloader_parent():
    threading.Thread(target=timer_thread, daemon=True).start()

@app.route('/')
@app.route('/tournament/<tournament_id>')
@with_tournament
def client(tournament_id, tournament_data):
    return render_template('client.html', tournament_id=tournament_id, name=tournament_data['name'])


@app.route('/tournaments/<tournament_id>')
@with_tournament
def legacy_client(tournament_id, tournament_data):
    return redirect(url_for('client', tournament_id=tournament_id))


@app.route('/api/tournaments')
def api_tournaments():
    with state_lock:
        entries = tournament_entries()
    return jsonify([
        {'name': name, 'url': url_for('client', tournament_id=identifier)}
        for identifier, name in entries
    ])


@app.route('/api/state')
@app.route('/tournaments/<tournament_id>/api/state')
@app.route('/tournament/<tournament_id>/api/state')
@with_tournament
def api_state(tournament_id, tournament_data):
    now = utcnow()
    tournament_data = restart_if_due(tournament_id, tournament_data, now)

    if tournament_data['levels']:
        current = tournament_data['levels'][tournament_data['current_index']]
        is_break = current['type'] == 'break'
        
        # Для перерыва номер уровня не показываем
        level_num = sum(1 for lev in tournament_data['levels'][:tournament_data['current_index']+1] if lev['type'] == 'level') if not is_break else '-'
        
        # Для перерыва блайнды не показываем
        blinds = f"{current.get('small_blind', 0)} / {current.get('big_blind', 0)}" if not is_break else '-'
        
        # Получаем информацию о следующем уровне
        next_index = tournament_data['current_index'] + 1
        if next_index < len(tournament_data['levels']):
            next_level_data = tournament_data['levels'][next_index]
            # Если следующий уровень - перерыв
            if next_level_data['type'] == 'break':
                next_level = 'Перерыв'
                next_blinds = f"{next_level_data['duration']} мин"
            else:
                # Ищем следующий уровень с блайндами
                level_count = sum(1 for lev in tournament_data['levels'][:next_index+1] if lev['type'] == 'level')
                next_level = level_count
                next_blinds = f"{next_level_data['small_blind']} / {next_level_data['big_blind']}"
        else:
            next_level = '-'
            next_blinds = '-'
            
        # Вычисляем средний стек
        avg_stack = int(tournament_data['chips_in_play'] / tournament_data['players']) if tournament_data['players'] > 0 else 0
        big_blind = current.get('big_blind', 0) if tournament_data['levels'] and not is_break else 0 # Для вычисления среднего стека в больших блайндах
        avg_stack_bb = round(avg_stack / big_blind, 1) if big_blind > 0 else '-'
    else:
        is_break = False
        level_num = '-'
        blinds = '-'
        next_level = '-'
        next_blinds = '-'
        avg_stack = 0
        avg_stack_bb = '-'
        
    response_data = {
        'level': level_num,
        'blinds': blinds,
        'is_break': is_break,
        'remaining': tournament_data['remaining_time'],
        'players': tournament_data['players'],
        'max_players': tournament_data['max_players'],
        'chips': int(tournament_data['chips_in_play']),
        'avg_stack': avg_stack,
        'avg_stack_bb': avg_stack_bb,
        'paused': tournament_data['paused'],
        'running': timer_running(tournament_data, now),
        'next_level': next_level,
        'next_blinds': next_blinds,
        'rebuys_count': tournament_data['rebuys_count'],
        'double_rebuys_count': tournament_data['double_rebuys_count'],
        'addons_count': tournament_data['addons_count'],
        'starting_stack': tournament_data['starting_stack'],
        'rebuy_stack': tournament_data['rebuy_stack'],
        'double_rebuy_stack': tournament_data['double_rebuy_stack'],
        'addon_chips': tournament_data['addon_chips'],
        'finished': tournament_data['finished'],
        'waiting_for_start': waiting_for_start(tournament_data),
        'next_start_time': tournament_data['next_start_time'].strftime('%Y-%m-%dT%H:%M:%S') if tournament_data['next_start_time'] else None,
        'auto_switch_count': tournament_data['auto_switch_count'],
        'theme': current_theme_vars(tournament_data),
    }

    # Если запрос от XHR (AJAX), отправляем полные данные
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify(response_data)
    
    # Для обычных запросов отправляем только базовые данные
    return jsonify({k: v for k, v in response_data.items() if k not in 
        ['rebuys_count', 'double_rebuys_count', 'addons_count', 'starting_stack', 'rebuy_stack', 'double_rebuy_stack', 'addon_chips']})

@app.route('/admin/login', methods=['GET', 'POST'])
@app.route('/tournaments/<tournament_id>/admin/login', methods=['GET', 'POST'])
@app.route('/tournament/<tournament_id>/admin/login', methods=['GET', 'POST'])
@with_tournament
def admin_login(tournament_id, tournament_data):
    catalog = tournament_id is None and request.args.get('catalog') == '1'
    if request.method == 'POST':
        if request.form.get('password') == ADMIN_PASSWORD:
            session['admin'] = True
            if catalog:
                return redirect(url_for('tournament_list'))
            return redirect(url_for('admin', tournament_id=tournament_id))
        return redirect(url_for('admin_login', tournament_id=tournament_id, error='1',
                                catalog='1' if catalog else None))
    return render_template('login.html', tournament_id=tournament_id)


@app.route('/admin/tournaments', methods=['GET', 'POST'])
def tournament_list():
    if not session.get('admin'):
        return redirect(url_for('admin_login', catalog='1'))

    name = ''
    slug = ''
    error = None
    status = 200
    if request.method == 'POST':
        with state_lock:
            name = request.form.get('name', '').strip()
            slug = request.form.get('slug', '').strip().lower()
            if not 1 <= len(name) <= 100:
                error = 'Введите название длиной от 1 до 100 символов.'
                status = 400
            elif slug and not valid_tournament_id(slug):
                error = 'Для адреса используйте до 30 латинских букв, цифр и дефисов между словами.'
                status = 400
            elif slug and tournament_id_taken(slug):
                error = 'Этот адрес уже занят. Укажите другой.'
                status = 409
            else:
                tournament_id = slug or next_tournament_id()
                data = new_tournament()
                data['name'] = name
                try:
                    TOURNAMENTS_DIR.mkdir(exist_ok=True)
                    save_data(tournament_id, data)
                except OSError:
                    logging.exception("Cannot create tournament %s", tournament_id)
                    error = 'Не удалось сохранить турнир. Попробуйте ещё раз.'
                    status = 500
                else:
                    tournament_delete_tokens[tournament_id] = secrets.token_urlsafe(32)
                    return redirect(url_for('admin', tournament_id=tournament_id), code=303)

    with state_lock:
        entries = tournament_entries()
        delete_tokens = tournament_delete_tokens.copy()
    return render_template('tournaments.html', entries=entries, delete_tokens=delete_tokens, name=name[:100],
                           slug=slug[:MAX_TOURNAMENT_ID_LENGTH], error=error), status


@app.route('/admin/tournaments/<tournament_id>/delete', methods=['POST'])
@with_tournament
def delete_tournament(tournament_id, tournament_data):
    if not session.get('admin'):
        return redirect(url_for('admin_login', catalog='1'))
    if tournament_id is None:
        abort(404)

    token = request.form.get('delete_token', '')
    if not secrets.compare_digest(token.encode(), tournament_delete_tokens[tournament_id].encode()):
        abort(400, description='Обновите список турниров и подтвердите удаление ещё раз.')

    path = tournament_file(tournament_id)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        logging.exception("Cannot delete tournament %s", tournament_id)
        flash('Не удалось удалить турнир. Попробуйте ещё раз.', 'error')
        return redirect(url_for('tournament_list'), code=303)

    del tournaments[tournament_id]
    del tournament_delete_tokens[tournament_id]
    if legacy_files.pop(tournament_id, None) is not None:
        del legacy_aliases[path.stem]
    flash(f'Турнир «{tournament_data["name"]}» удалён.', 'success')
    return redirect(url_for('tournament_list'), code=303)


@app.route('/admin', methods=['GET', 'POST'])
@app.route('/tournaments/<tournament_id>/admin', methods=['GET', 'POST'])
@app.route('/tournament/<tournament_id>/admin', methods=['GET', 'POST'])
@with_tournament
def admin(tournament_id, tournament_data):
    if not session.get('admin'):
        return redirect(url_for('admin_login', tournament_id=tournament_id))

    if request.method == 'POST':
        tournament_data = tournament_data.copy()
        action = request.form.get('action')
        if action == 'start_tournament':
            if not tournament_data['levels']:
                flash('Сначала добавьте уровни турнира.')
            elif not tournament_data['start_time']:
                tournament_data['start_time'] = utcnow()
                tournament_data['next_start_time'] = None
                tournament_data['paused'] = False
                tournament_data['finished'] = False
                save_data(tournament_id, tournament_data)
            return redirect(url_for('admin', tournament_id=tournament_id), code=303)
        if action == 'set_start_time':
            # Преобразуем локальное время в UTC, учитывая смещение часового пояса
            start_time = datetime.fromisoformat(request.form['start_time'])
            tournament_data['start_time'] = start_time - timedelta(hours=TIMEZONE_OFFSET)
            tournament_data['next_start_time'] = None  # Сбрасываем, если запускаем вручную
            tournament_data['finished'] = False
        elif action == 'pause':
            tournament_data['paused'] = not tournament_data['paused']
        elif action == 'set_remaining_time':
            minutes = request.form.get('minutes', 0, type=int)
            seconds = request.form.get('seconds', 0, type=int)
            if minutes >= 0 and 0 <= seconds < 60:
                tournament_data['remaining_time'] = minutes * 60 + seconds
        elif action == 'next_level':
            if tournament_data['current_index'] < len(tournament_data['levels']) - 1:
                tournament_data['current_index'] += 1
                tournament_data['remaining_time'] = tournament_data['levels'][tournament_data['current_index']]['duration'] * 60
        elif action == 'prev_level':
            if tournament_data['current_index'] > 0:
                tournament_data['current_index'] -= 1
                tournament_data['remaining_time'] = tournament_data['levels'][tournament_data['current_index']]['duration'] * 60
        elif action == 'set_players':
            new_players = request.form.get('players', type=int)
            if new_players is not None and new_players >= 0:
                old_max = tournament_data['max_players']
                tournament_data['players'] = new_players
                if new_players > old_max:
                    tournament_data['max_players'] = new_players
                    recalculate_chips(tournament_data)
        elif action == 'add_player':
            tournament_data['players'] += 1
            if tournament_data['players'] > tournament_data['max_players']:
                tournament_data['max_players'] = tournament_data['players']
            recalculate_chips(tournament_data)
        elif action == 'remove_player':
            if tournament_data['players'] > 0:
                tournament_data['players'] -= 1
        elif action == 'add_rebuy':
            tournament_data['rebuys_count'] += 1
            recalculate_chips(tournament_data)
        elif action == 'remove_rebuy':
            if tournament_data['rebuys_count'] > 0:
                tournament_data['rebuys_count'] -= 1
            recalculate_chips(tournament_data)
        elif action == 'set_rebuys':
            new_rebuys = request.form.get('rebuys', type=int)
            if new_rebuys is not None and new_rebuys >= 0:
                tournament_data['rebuys_count'] = new_rebuys
            recalculate_chips(tournament_data)
        elif action == 'add_double_rebuy':
            tournament_data['double_rebuys_count'] += 1
            recalculate_chips(tournament_data)
        elif action == 'remove_double_rebuy':
            if tournament_data['double_rebuys_count'] > 0:
                tournament_data['double_rebuys_count'] -= 1
            recalculate_chips(tournament_data)
        elif action == 'set_double_rebuys':
            new_double_rebuys = request.form.get('double_rebuys', type=int)
            if new_double_rebuys is not None and new_double_rebuys >= 0:
                tournament_data['double_rebuys_count'] = new_double_rebuys
            recalculate_chips(tournament_data)
        elif action == 'add_addon':
            tournament_data['addons_count'] += 1
            recalculate_chips(tournament_data)
        elif action == 'remove_addon':
            if tournament_data['addons_count'] > 0:
                tournament_data['addons_count'] -= 1
            recalculate_chips(tournament_data)
        elif action == 'set_addons':
            new_addons = request.form.get('addons', type=int)
            if new_addons is not None and new_addons >= 0:
                tournament_data['addons_count'] = new_addons
            recalculate_chips(tournament_data)
        elif action == 'set_starting_stack':
            new_stack = request.form.get('starting_stack', type=int)
            if new_stack is not None and new_stack >= 0:
                tournament_data['starting_stack'] = new_stack
                recalculate_chips(tournament_data)
        elif action == 'set_rebuy_stack':
            new_stack = request.form.get('rebuy_stack', type=int)
            if new_stack is not None and new_stack >= 0:
                tournament_data['rebuy_stack'] = new_stack
                recalculate_chips(tournament_data)
        elif action == 'set_double_rebuy_stack':
            new_stack = request.form.get('double_rebuy_stack', type=int)
            if new_stack is not None and new_stack >= 0:
                tournament_data['double_rebuy_stack'] = new_stack
                recalculate_chips(tournament_data)
        elif action == 'set_addon_chips':
            new_chips = request.form.get('addon_chips', type=int)
            if new_chips is not None and new_chips >= 0:
                tournament_data['addon_chips'] = new_chips
                recalculate_chips(tournament_data)
        elif action == 'set_max_players':
            new_max = request.form.get('max_players', type=int)
            if new_max is not None and new_max >= 0:
                tournament_data['max_players'] = new_max
                recalculate_chips(tournament_data)
        elif action == 'set_theme':
            preset = THEME_PRESETS.get(request.form.get('preset', ''))
            accent = preset['accent'] if preset else request.form.get('accent', '')
            background = preset['background'] if preset else request.form.get('background', '')
            if HEX_COLOR_RE.match(accent) and HEX_COLOR_RE.match(background):
                tournament_data['theme'] = {'accent': accent.lower(), 'background': background.lower()}
                logging.info(f"Theme set: {tournament_data['theme']}")
        elif action == 'reset_theme':
            tournament_data['theme'] = None
        elif action == 'update_levels':
            levels = []
            i = 0
            while f'duration_{i}' in request.form:
                is_break = f'is_break_{i}' in request.form
                duration = int(request.form[f'duration_{i}'])
                if is_break:
                    levels.append({'type': 'break', 'duration': duration, 'small_blind': 0, 'big_blind': 0})
                else:
                    small = int(request.form[f'small_{i}'] or 0)
                    big = int(request.form[f'big_{i}'] or 0)
                    levels.append({'type': 'level', 'duration': duration, 'small_blind': small, 'big_blind': big})
                i += 1
            tournament_data['levels'] = levels
            if tournament_data['current_index'] >= len(levels):
                tournament_data['current_index'] = max(0, len(levels) - 1)
            tournament_data['remaining_time'] = levels[tournament_data['current_index']]['duration'] * 60 if levels else 0
        elif action == 'add_row':
            # Handled in JS
            pass
        elif action == 'finish_tournament':
            if not tournament_data['finished']:
                if tournament_data['next_start_time'] and tournament_data['next_start_time'] > utcnow():
                    tournament_data['finished'] = True
                    logging.info("Tournament finished successfully.")
                else:
                    logging.warning("Cannot finish: next_start_time is in the past or not set.")
        elif action == 'set_next_start':
            next_time_str = request.form.get('next_start_time')
            if next_time_str:
                try:
                    local_dt = datetime.strptime(next_time_str, '%Y-%m-%dT%H:%M')
                    utc_dt = local_dt - timedelta(hours=TIMEZONE_OFFSET)
                    tournament_data['next_start_time'] = utc_dt
                    logging.info(f"Next start time set to {utc_dt} UTC")
                except ValueError:
                    logging.error("Invalid next_start_time format")

        save_data(tournament_id, tournament_data)

    # Копируем данные для шаблона
    template_data = tournament_data.copy()
    if template_data['start_time']:
        # Конвертируем UTC время в локальное для отображения
        template_data['start_time'] = template_data['start_time'] + timedelta(hours=TIMEZONE_OFFSET)
    if template_data['next_start_time']:
        template_data['next_start_time'] = template_data['next_start_time'] + timedelta(hours=TIMEZONE_OFFSET)
    return render_template('admin.html', data=template_data, theme=current_theme(tournament_data),
                           theme_presets=THEME_PRESETS, tournament_id=tournament_id,
                           entries=tournament_entries())

@app.route('/api/export_levels')
@app.route('/tournaments/<tournament_id>/api/export_levels')
@app.route('/tournament/<tournament_id>/api/export_levels')
@with_tournament
def export_levels(tournament_id, tournament_data):
    if not session.get('admin'):
        return jsonify({'error': 'Unauthorized'}), 403
    return jsonify(tournament_data['levels'])

@app.route('/api/import_levels', methods=['POST'])
@app.route('/tournaments/<tournament_id>/api/import_levels', methods=['POST'])
@app.route('/tournament/<tournament_id>/api/import_levels', methods=['POST'])
@with_tournament
def import_levels(tournament_id, tournament_data):
    if not session.get('admin'):
        return jsonify({'error': 'Unauthorized'}), 403

    try:
        levels = request.get_json()
        if not isinstance(levels, list):
            return jsonify({'error': 'Invalid format'}), 400

        for i, lvl in enumerate(levels):
            if not isinstance(lvl, dict):
                return jsonify({'error': f'Level {i} is not an object'}), 400
            if 'type' not in lvl or lvl['type'] not in ['level', 'break']:
                return jsonify({'error': f'Invalid type in level {i}'}), 400
            if 'duration' not in lvl or not isinstance(lvl['duration'], int) or lvl['duration'] <= 0:
                return jsonify({'error': f'Invalid duration in level {i}'}), 400
            if lvl['type'] == 'level':
                if any(type(lvl.get(key)) is not int or lvl[key] < 0 for key in ('small_blind', 'big_blind')):
                    return jsonify({'error': f'Invalid blinds in level {i}'}), 400

        tournament_data = tournament_data.copy()
        tournament_data['levels'] = levels
        tournament_data['current_index'] = 0
        if levels:
            tournament_data['remaining_time'] = levels[0]['duration'] * 60
        else:
            tournament_data['remaining_time'] = 0

        save_data(tournament_id, tournament_data)
        logging.info(f"Levels imported: {len(levels)} levels")

        return jsonify({
            'success': True,
            'count': len(levels),
            'levels': levels  
        })
    except Exception as e:
        logging.error(f"Import error: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/theme.css')
@app.route('/tournaments/<tournament_id>/theme.css')
@app.route('/tournament/<tournament_id>/theme.css')
@with_tournament
def theme_css(tournament_id, tournament_data):
    """Текущая палитра как CSS-переменные — подключается во всех шаблонах до основных стилей"""
    body = ':root {\n' + ''.join(f'    {k}: {v};\n' for k, v in current_theme_vars(tournament_data).items()) + \
           '    color-scheme: var(--color-scheme);\n}\n'
    return app.response_class(body, mimetype='text/css', headers={'Cache-Control': 'no-store'})

@app.route('/api/structure')
@app.route('/tournaments/<tournament_id>/api/structure')
@app.route('/tournament/<tournament_id>/api/structure')
@with_tournament
def api_structure(tournament_id, tournament_data):
    current_idx = tournament_data['current_index']
    is_break = (current_idx < len(tournament_data['levels']) and 
                tournament_data['levels'][current_idx].get('type') == 'break')
    
    return jsonify({
        'levels': tournament_data['levels'],
        'current_index': current_idx,
        'is_break': is_break,
        'remaining': tournament_data['remaining_time'],
        'theme': current_theme_vars(tournament_data),
        'updated_at': datetime.now().isoformat()
    })

@app.route('/structure')
@app.route('/tournaments/<tournament_id>/structure')
@app.route('/tournament/<tournament_id>/structure')
@with_tournament
def structure_page(tournament_id, tournament_data):
    """Публичная страница: структура турнира"""
    return render_template('structure.html', tournament_id=tournament_id, name=tournament_data['name'])

if __name__ == '__main__':
    app.run(debug=True)
