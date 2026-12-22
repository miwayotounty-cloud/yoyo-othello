import os
import random
import sqlite3
import threading
from flask import Flask, jsonify, request, send_from_directory, session

app = Flask(__name__, static_folder='.')
app.secret_key = os.environ.get('SECRET_KEY', 'yoyo-othello-secret-change-me')
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', 'yoyo-admin')
YOYO_API_KEY = os.environ.get('YOYO_API_KEY', 'yoyo-sync-key-change-me')
DB_PATH = os.environ.get('DB_PATH', 'othello.db')
COST_PER_MOVE = 100

lock = threading.Lock()


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute('''
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                pin TEXT UNIQUE NOT NULL,
                points INTEGER DEFAULT 0,
                free_moves INTEGER DEFAULT 0,
                pin_claimed INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        cols = {r['name'] for r in conn.execute('PRAGMA table_info(users)').fetchall()}
        if 'pin_claimed' not in cols:
            conn.execute('ALTER TABLE users ADD COLUMN pin_claimed INTEGER DEFAULT 1')

        conn.execute('''
            CREATE TABLE IF NOT EXISTS game_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                board TEXT NOT NULL,
                turn TEXT NOT NULL,
                last_actor TEXT DEFAULT '',
                message TEXT DEFAULT '対局開始！黒の番です。'
            )
        ''')
        row = conn.execute('SELECT id FROM game_state WHERE id = 1').fetchone()
        if not row:
            conn.execute(
                'INSERT INTO game_state (id, board, turn, last_actor, message) VALUES (1, ?, ?, ?, ?)',
                (initial_board_str(), 'B', '', '対局開始！黒（あなた）の番です。')
            )
        conn.commit()


def initial_board_str():
    b = [['.' for _ in range(8)] for _ in range(8)]
    b[3][3] = 'W'
    b[3][4] = 'B'
    b[4][3] = 'B'
    b[4][4] = 'W'
    return '\n'.join(''.join(row) for row in b)


def str_to_board(s):
    return [list(line) for line in s.splitlines()]


def board_to_str(b):
    return '\n'.join(''.join(row) for row in b)


DIRS = [(-1, -1), (-1, 0), (-1, 1),
        (0, -1),           (0, 1),
        (1, -1),  (1, 0),  (1, 1)]


def flips_for_move(board, r, c, color):
    if board[r][c] != '.':
        return []
    opp = 'W' if color == 'B' else 'B'
    all_flips = []
    for dr, dc in DIRS:
        line = []
        nr, nc = r + dr, c + dc
        while 0 <= nr < 8 and 0 <= nc < 8 and board[nr][nc] == opp:
            line.append((nr, nc))
            nr += dr
            nc += dc
        if line and 0 <= nr < 8 and 0 <= nc < 8 and board[nr][nc] == color:
            all_flips.extend(line)
    return all_flips


def valid_moves(board, color):
    moves = []
    for r in range(8):
        for c in range(8):
            if flips_for_move(board, r, c, color):
                moves.append([r, c])
    return moves


def count_stones(board):
    b_cnt = sum(cell == 'B' for row in board for cell in row)
    w_cnt = sum(cell == 'W' for row in board for cell in row)
    return b_cnt, w_cnt


def generate_unique_pin(conn):
    used = {row['pin'] for row in conn.execute('SELECT pin FROM users').fetchall()}
    if len(used) >= 10000:
        return None
    for _ in range(500):
        pin = f"{random.randint(0, 9999):04d}"
        if pin not in used:
            return pin
    for i in range(10000):
        pin = f"{i:04d}"
        if pin not in used:
            return pin
    return None


# --- ページ分離 ---
@app.route('/')
def index_listener():
    return send_from_directory('.', 'index.html')


@app.route('/admin')
def index_admin():
    return send_from_directory('.', 'admin.html')


# --- 状態取得 ---
@app.route('/api/state', methods=['GET'])
def api_state():
    with get_db() as conn:
        g = conn.execute('SELECT * FROM game_state WHERE id = 1').fetchone()
        board = str_to_board(g['board'])
        b_cnt, w_cnt = count_stones(board)
        user_info = None
        if session.get('user_id'):
            u = conn.execute(
                'SELECT id, name, pin, points, free_moves FROM users WHERE id = ?',
                (session['user_id'],)
            ).fetchone()
            if u:
                user_info = dict(u)
            else:
                session.pop('user_id', None)
        return jsonify({
            'board': board,
            'turn': g['turn'],
            'last_actor': g['last_actor'],
            'message': g['message'],
            'counts': {'B': b_cnt, 'W': w_cnt},
            'valid_moves': valid_moves(board, g['turn']) if g['turn'] in ('B', 'W') else [],
            'is_admin': bool(session.get('is_admin')),
            'user': user_info,
            'cost': COST_PER_MOVE
        })


# --- リスナー登録・ログイン ---
@app.route('/api/register', methods=['POST'])
def api_register():
    data = request.get_json(force=True)
    name = (data.get('name') or '').strip()
    pin = (data.get('pin') or '').strip()

    if not name:
        return jsonify({'error': 'ニックネームを入力してください。'}), 400
    if pin and (len(pin) != 4 or not pin.isdigit()):
        return jsonify({'error': 'PINは半角数字4桁で入力するか、空欄（自動発行）にしてください。'}), 400

    with lock, get_db() as conn:
        existing = conn.execute(
            'SELECT id, pin, pin_claimed FROM users WHERE name = ?',
            (name,)
        ).fetchone()

        if existing:
            if int(existing['pin_claimed'] or 0) == 1:
                return jsonify({'error': 'そのニックネームは既に登録されています。ログインしてください。'}), 409

            # ヨヨが仮発行しただけの状態 → 初回だけ本人がPINを確定できる
            if not pin:
                new_pin = generate_unique_pin(conn)
                if not new_pin:
                    return jsonify({'error': 'PINの空きがありません。'}), 500
            else:
                conflict = conn.execute(
                    'SELECT id FROM users WHERE pin = ? AND id != ?',
                    (pin, existing['id'])
                ).fetchone()
                if conflict:
                    return jsonify({'error': 'その4桁PINは他の人と被っています。別の4桁にするか空欄で自動発行してください。'}), 409
                new_pin = pin

            conn.execute(
                'UPDATE users SET pin = ?, pin_claimed = 1 WHERE id = ?',
                (new_pin, existing['id'])
            )
            conn.commit()
            session['user_id'] = existing['id']
            return jsonify({'ok': True, 'name': name, 'pin': new_pin, 'claimed': True})

        if not pin:
            pin = generate_unique_pin(conn)
            if not pin:
                return jsonify({'error': 'PINの空きがありません。'}), 500
        else:
            if conn.execute('SELECT id FROM users WHERE pin = ?', (pin,)).fetchone():
                return jsonify({'error': 'その4桁PINは他の人と被っています。別の4桁にするか空欄で自動発行してください。'}), 409

        cur = conn.execute(
            'INSERT INTO users (name, pin, points, free_moves, pin_claimed) VALUES (?, ?, 0, 0, 1)',
            (name, pin)
        )
        conn.commit()
        session['user_id'] = cur.lastrowid
        return jsonify({'ok': True, 'name': name, 'pin': pin, 'claimed': False})


@app.route('/api/login', methods=['POST'])
def api_login():
    data = request.get_json(force=True)
    name = (data.get('name') or '').strip()
    pin = (data.get('pin') or '').strip()
    if not name or not pin:
        return jsonify({'error': 'ニックネームと4桁PINを入力してください。'}), 400

    with get_db() as conn:
        u = conn.execute(
            'SELECT id, name, pin, points, free_moves FROM users WHERE name = ? AND pin = ?',
            (name, pin)
        ).fetchone()
        if not u:
            return jsonify({'error': 'ニックネームまたはPINが違います。'}), 401
        session['user_id'] = u['id']
        return jsonify({'ok': True, 'user': dict(u)})


@app.route('/api/logout', methods=['POST'])
def api_logout():
    session.pop('user_id', None)
    return jsonify({'ok': True})


# --- 管理者認証・操作 ---
@app.route('/api/admin/login', methods=['POST'])
def api_admin_login():
    data = request.get_json(force=True)
    pw = data.get('password') or ''
    if pw != ADMIN_PASSWORD:
        return jsonify({'error': '管理者パスワードが違います。'}), 401
    session['is_admin'] = True
    return jsonify({'ok': True})


@app.route('/api/admin/logout', methods=['POST'])
def api_admin_logout():
    session.pop('is_admin', None)
    return jsonify({'ok': True})


@app.route('/api/admin/users', methods=['GET'])
def api_admin_users():
    if not session.get('is_admin'):
        return jsonify({'error': '管理者ログインが必要です。'}), 403
    with get_db() as conn:
        rows = conn.execute(
            'SELECT id, name, pin, points, free_moves, pin_claimed, created_at FROM users ORDER BY id DESC'
        ).fetchall()
        return jsonify({'users': [dict(r) for r in rows]})


@app.route('/api/admin/user/update', methods=['POST'])
def api_admin_user_update():
    if not session.get('is_admin'):
        return jsonify({'error': '管理者ログインが必要です。'}), 403
    data = request.get_json(force=True)
    user_id = data.get('id')
    add_points = int(data.get('add_points') or 0)
    add_free = int(data.get('add_free') or 0)

    with get_db() as conn:
        u = conn.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()
        if not u:
            return jsonify({'error': 'ユーザーが見つかりません。'}), 404
        new_points = max(0, u['points'] + add_points)
        new_free = max(0, u['free_moves'] + add_free)
        conn.execute(
            'UPDATE users SET points = ?, free_moves = ? WHERE id = ?',
            (new_points, new_free, user_id)
        )
        conn.commit()
        return jsonify({'ok': True, 'points': new_points, 'free_moves': new_free})


@app.route('/api/admin/reset', methods=['POST'])
def api_admin_reset():
    if not session.get('is_admin'):
        return jsonify({'error': '管理者ログインが必要です。'}), 403
    with lock, get_db() as conn:
        conn.execute(
            'UPDATE game_state SET board = ?, turn = ?, last_actor = ?, message = ? WHERE id = 1',
            (initial_board_str(), 'B', '', '盤面をリセットしました。黒（あなた）の番です。')
        )
        conn.commit()
    return jsonify({'ok': True})


# --- ヨヨ（yoyo-iriam.py）直接連携用API ---
@app.route('/api/yoyo/sync', methods=['POST'])
def api_yoyo_sync():
    api_key = request.headers.get('X-API-Key') or ''
    if api_key != YOYO_API_KEY:
        return jsonify({'error': 'APIキーが正しくありません。'}), 401

    data = request.get_json(force=True)
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'name は必須です。'}), 400

    # mode: 'add'（加算）または 'set'（上書き）
    mode = data.get('mode', 'add')
    points = data.get('points')
    free_moves = data.get('free_moves')

    with lock, get_db() as conn:
        u = conn.execute('SELECT * FROM users WHERE name = ?', (name,)).fetchone()
        if not u:
            pin = generate_unique_pin(conn)
            if not pin:
                return jsonify({'error': 'PINの空きがありません。'}), 500
            init_pts = max(0, int(points or 0))
            init_free = max(0, int(free_moves or 0))
            conn.execute(
                'INSERT INTO users (name, pin, points, free_moves, pin_claimed) VALUES (?, ?, ?, ?, 0)',
                (name, pin, init_pts, init_free)
            )
            conn.commit()
            return jsonify({
                'ok': True, 'created': True, 'name': name, 'pin': pin,
                'points': init_pts, 'free_moves': init_free, 'pin_claimed': 0
            })

        new_pts = u['points']
        new_free = u['free_moves']
        if points is not None:
            new_pts = max(0, int(points) if mode == 'set' else u['points'] + int(points))
        if free_moves is not None:
            new_free = max(0, int(free_moves) if mode == 'set' else u['free_moves'] + int(free_moves))

        conn.execute(
            'UPDATE users SET points = ?, free_moves = ? WHERE id = ?',
            (new_pts, new_free, u['id'])
        )
        conn.commit()
        return jsonify({
            'ok': True, 'created': False, 'name': name, 'pin': u['pin'],
            'points': new_pts, 'free_moves': new_free, 'pin_claimed': int(u['pin_claimed'] or 0)
        })


# --- 対局処理 ---
@app.route('/api/move', methods=['POST'])
def api_move():
    data = request.get_json(force=True)
    r = data.get('r')
    c = data.get('c')
    if not (isinstance(r, int) and isinstance(c, int) and 0 <= r < 8 and 0 <= c < 8):
        return jsonify({'error': '無効なマスです。'}), 400

    with lock, get_db() as conn:
        g = conn.execute('SELECT * FROM game_state WHERE id = 1').fetchone()
        turn = g['turn']
        board = str_to_board(g['board'])

        if turn == 'END':
            return jsonify({'error': '対局は終了しています。'}), 400

        flips = flips_for_move(board, r, c, turn)
        if not flips:
            return jsonify({'error': 'そこには置けません。'}), 400

        actor_name = ''
        if turn == 'B':
            if not session.get('is_admin'):
                return jsonify({'error': '黒の番は管理者（あなた）だけ打てます。'}), 403
            actor_name = '黒（管理者）'
        else:
            uid = session.get('user_id')
            if not uid:
                return jsonify({'error': '白を打つにはニックネーム＋4桁PINで参加してください。'}), 401
            u = conn.execute('SELECT * FROM users WHERE id = ?', (uid,)).fetchone()
            if not u:
                return jsonify({'error': 'ユーザー情報が見つかりません。'}), 401
            if u['free_moves'] > 0:
                conn.execute('UPDATE users SET free_moves = free_moves - 1 WHERE id = ?', (uid,))
                actor_name = f"{u['name']}（無料枠）"
            elif u['points'] >= COST_PER_MOVE:
                conn.execute('UPDATE users SET points = points - ? WHERE id = ?', (COST_PER_MOVE, uid))
                actor_name = f"{u['name']}（{COST_PER_MOVE}pt）"
            else:
                return jsonify({'error': f'ポイントが足りません（1手{COST_PER_MOVE}ptまたは無料枠1回が必要です）。'}), 400

        board[r][c] = turn
        for fr, fc in flips:
            board[fr][fc] = turn

        next_turn = 'W' if turn == 'B' else 'B'
        if not valid_moves(board, next_turn):
            if valid_moves(board, turn):
                next_turn = turn
                msg = f"{actor_name} が打ちました！相手は置ける場所がないためパスです。"
            else:
                next_turn = 'END'
                b_cnt, w_cnt = count_stones(board)
                winner = '黒（あなた）の勝ち！' if b_cnt > w_cnt else ('白（みんな）の勝ち！' if w_cnt > b_cnt else '引き分け！')
                msg = f"対局終了！ 黒 {b_cnt} - 白 {w_cnt} → {winner}"
        else:
            turn_label = '黒（あなた）' if next_turn == 'B' else '白（みんなの番）'
            msg = f"{actor_name} が打ちました！次は {turn_label} です。"

        conn.execute(
            'UPDATE game_state SET board = ?, turn = ?, last_actor = ?, message = ? WHERE id = 1',
            (board_to_str(board), next_turn, actor_name, msg)
        )
        conn.commit()
        return jsonify({'ok': True, 'message': msg})


init_db()

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
