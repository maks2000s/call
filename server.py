from flask import Flask, render_template, request, jsonify
from flask_socketio import SocketIO, emit
import os
import sys

if sys.platform == 'win32':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

app = Flask(__name__)
app.config['SECRET_KEY'] = 'your-secret-key-here-change-in-production'

socketio = SocketIO(
    app,
    cors_allowed_origins="*",
    async_mode='eventlet',
    logger=False,
    engineio_logger=False,
    ping_timeout=60,
    ping_interval=25,
)

# {username: sid}
users = {}

# {room_id: {caller, callee, active}}
calls = {}


def find_call_for_user(username):
    for room_id, call in list(calls.items()):
        if call.get('caller') == username or call.get('callee') == username:
            return room_id, call
    return None, None


def get_peer(call, username):
    if call.get('caller') == username:
        return call.get('callee')
    if call.get('callee') == username:
        return call.get('caller')
    return None


def get_busy_usernames():
    busy = set()
    for call in calls.values():
        if call.get('caller'):
            busy.add(call['caller'])
        if call.get('callee'):
            busy.add(call['callee'])
    return busy


def user_list_payload():
    return {
        'users': list(users.keys()),
        'busy': list(get_busy_usernames()),
    }


def broadcast_user_list():
    socketio.emit('user_list', user_list_payload(), namespace='/')


def end_call_room(room_id, reason='ended'):
    call = calls.pop(room_id, None)
    if not call:
        return False

    payload = {'room': room_id, 'reason': reason}
    for uname in (call.get('caller'), call.get('callee')):
        if not uname:
            continue
        sid = users.get(uname)
        if sid:
            try:
                socketio.emit('call_ended', payload, to=sid, namespace='/')
            except TypeError:
                socketio.emit('call_ended', payload, room=sid, namespace='/')
            print(f'📴 call_ended → {uname} ({sid[:8]}…)')
        else:
            print(f'⚠️ call_ended: {uname} не онлайн')

    print(f'📞 Звонок завершен ({reason}): {room_id}')
    broadcast_user_list()
    return True


def notify_user_call_ended(username, reason='ended', room=None):
    sid = users.get(username)
    if not sid:
        print(f'⚠️ notify call_ended: {username} не в users')
        return False
    payload = {'reason': reason}
    if room:
        payload['room'] = room
    try:
        socketio.emit('call_ended', payload, to=sid, namespace='/')
    except TypeError:
        socketio.emit('call_ended', payload, room=sid, namespace='/')
    print(f'📴 call_ended (direct) → {username}')
    return True


def resolve_and_end_call(data):
    """Надёжно найти и завершить звонок по room / username / target."""
    data = data or {}
    room_id = data.get('room') or None
    username = (data.get('username') or '').strip() or None
    target = (data.get('target') or '').strip() or None

    ended = False
    ended_room = None

    if room_id and room_id in calls:
        ended_room = room_id
        ended = end_call_room(room_id, reason='ended')

    if not ended and username:
        found_id, _ = find_call_for_user(username)
        if found_id:
            ended_room = found_id
            ended = end_call_room(found_id, reason='ended')

    if not ended and target:
        found_id, _ = find_call_for_user(target)
        if found_id:
            ended_room = found_id
            ended = end_call_room(found_id, reason='ended')

    # Всегда дополнительно пнуть собеседника (на случай гонки SID)
    if target:
        notify_user_call_ended(target, reason='ended', room=ended_room)

    if not ended and not target:
        print(f'⚠️ end_call: не найдено room={room_id} user={username} target={target}')

    return {'ok': True, 'ended': ended, 'room': ended_room}


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/end-call', methods=['POST'])
def api_end_call():
    """HTTP-запасной путь: после фона Socket.IO иногда не доставляет end_call."""
    data = request.get_json(silent=True) or {}
    result = resolve_and_end_call(data)
    return jsonify(result)


@app.route('/api/ice-servers')
def ice_servers():
    relay_only = request.args.get('relay') == '1'

    servers = [
        {'urls': 'stun:stun.l.google.com:19302'},
        {'urls': 'stun:stun.cloudflare.com:3478'},
        {'urls': 'stun:stun.relay.metered.ca:80'},
    ]

    turn_url = os.environ.get('TURN_URL')
    if turn_url:
        servers.insert(0, {
            'urls': [u.strip() for u in turn_url.split(',')],
            'username': os.environ.get('TURN_USER', ''),
            'credential': os.environ.get('TURN_PASS', ''),
        })

    servers.extend([
        {
            'urls': [
                'turn:openrelay.metered.ca:80',
                'turn:openrelay.metered.ca:443',
                'turn:openrelay.metered.ca:443?transport=tcp',
                'turns:openrelay.metered.ca:443',
            ],
            'username': 'openrelayproject',
            'credential': 'openrelayproject',
        },
        {
            'urls': [
                'turn:staticauth.openrelay.metered.ca:80',
                'turn:staticauth.openrelay.metered.ca:443',
                'turns:staticauth.openrelay.metered.ca:443',
            ],
            'username': 'openrelayproject',
            'credential': 'openrelayprojectsecret',
        },
        {
            'urls': [
                'turn:freestun.net:3478',
                'turn:freestun.net:3478?transport=tcp',
            ],
            'username': 'free',
            'credential': 'free',
        },
    ])

    if relay_only:
        servers = [s for s in servers if 'turn' in str(s.get('urls', '')).lower()]

    return jsonify({
        'iceServers': servers,
        'iceTransportPolicy': 'relay' if relay_only else 'all',
    })


@socketio.on('connect')
def handle_connect():
    print(f'🔌 Клиент подключен: {request.sid}')
    emit('user_list', user_list_payload())


@socketio.on('disconnect')
def handle_disconnect():
    left_user = None
    for username, sid in list(users.items()):
        if sid == request.sid:
            left_user = username
            del users[username]
            break

    if not left_user:
        return

    print(f'❌ {left_user} вышел из системы')
    broadcast_user_list()

    room_id, call = find_call_for_user(left_user)
    if not call:
        return

    peer = get_peer(call, left_user)
    if peer and peer in users:
        emit('peer_disconnected', {
            'peer': left_user,
            'room': room_id,
        }, room=users[peer])
        print(f'⚠️ {left_user} пропал во время звонка с {peer} — ждём возврата')


@socketio.on('register')
def handle_register(data):
    username = data.get('username')

    if not username:
        emit('registration_failed', {'error': 'Имя не может быть пустым'})
        return

    username = str(username).strip()
    if len(username) < 2:
        emit('registration_failed', {'error': 'Имя должно содержать минимум 2 символа'})
        return

    if username in users and users[username] != request.sid:
        print(f'🔄 {username} переподключился (сессия обновлена)')

    users[username] = request.sid
    print(f'✅ {username} вошел в систему')

    broadcast_user_list()
    emit('registration_success', {'username': username})

    # Восстановление активного звонка после refresh
    room_id, call = find_call_for_user(username)
    if not call:
        return

    peer = get_peer(call, username)
    role = 'caller' if call.get('caller') == username else 'callee'

    emit('active_call', {
        'peer': peer,
        'room': room_id,
        'role': role,
        'waitForOffer': True,
    }, room=request.sid)

    if peer and peer in users:
        emit('peer_reconnected', {
            'peer': username,
            'room': room_id,
        }, room=users[peer])
        print(f'🔁 Восстановление звонка {room_id}: {username} вернулся, уведомлён {peer}')


@socketio.on('offer')
def handle_offer(data):
    caller = data.get('caller')
    callee = data.get('callee')
    offer = data.get('offer')

    if callee not in users:
        emit('call_failed', {'error': 'Пользователь не найден'}, room=request.sid)
        return

    room_id = f'call_{caller}_{callee}'
    existing_id, existing = find_call_for_user(caller)
    same_pair = existing and get_peer(existing, caller) == callee

    # Resume / ICE между той же парой — ок
    if same_pair:
        room_id = existing_id
    else:
        # Звонящий уже в другом разговоре
        if existing:
            emit('call_failed', {
                'error': 'Сначала завершите текущий звонок',
                'busy': True,
            }, room=request.sid)
            return

        # Адресат занят (говорит с кем-то другим)
        callee_room, callee_call = find_call_for_user(callee)
        if callee_call and get_peer(callee_call, callee) != caller:
            emit('call_failed', {
                'error': f'{callee} сейчас занят',
                'busy': True,
            }, room=request.sid)
            print(f'⛔ {caller} → {callee}: занят')
            return

        calls[room_id] = {
            'caller': caller,
            'callee': callee,
            'active': True,
        }
        broadcast_user_list()

    payload = {
        'caller': caller,
        'offer': offer,
    }
    if data.get('iceRestart'):
        payload['iceRestart'] = True
    if data.get('resume'):
        payload['resume'] = True
    if data.get('useRelay'):
        payload['useRelay'] = True

    emit('offer', payload, room=users[callee])
    print(f'📞 Звонок/offer от {caller} к {callee}')


@socketio.on('answer')
def handle_answer(data):
    caller = data.get('caller')
    callee = data.get('callee')
    answer = data.get('answer')

    if caller in users:
        emit('answer', {
            'callee': callee,
            'answer': answer,
        }, room=users[caller])
        print(f'📞 {callee} ответил на звонок')


@socketio.on('ice_candidate')
def handle_ice_candidate(data):
    target = data.get('target')
    candidate = data.get('candidate')

    if target in users:
        emit('ice_candidate', {
            'candidate': candidate,
        }, room=users[target])


@socketio.on('decline_call')
def handle_decline_call(data):
    caller = data.get('caller')
    callee = data.get('callee')

    room_id, call = find_call_for_user(callee or '')
    if not call and caller:
        room_id, call = find_call_for_user(caller)

    if caller in users:
        emit('call_declined', {'callee': callee}, room=users[caller])

    if room_id and call:
        # Не шлём call_ended повторно звонящему — уже есть call_declined
        del calls[room_id]
        print(f'📞 Звонок отклонён: {room_id}')
        broadcast_user_list()
        return

    print(f'⚠️ decline_call: звонок не найден caller={caller} callee={callee}')


@socketio.on('end_call')
def handle_end_call(data):
    result = resolve_and_end_call(data)
    # Ack клиенту, что сервер обработал
    return result


if __name__ == '__main__':
    print('=' * 50)
    print('🚀 Сервер запущен!')
    print('📍 Локальный адрес: http://localhost:5000')
    print('📱 Для доступа через интернет: ngrok или cloudflared tunnel')
    if os.environ.get('TURN_URL'):
        print('✅ Свой TURN сервер настроен (TURN_URL)')
    else:
        print('⚠️  TURN не настроен — при VPN звук может не работать')
    print('=' * 50)

    socketio.run(
        app,
        host='0.0.0.0',
        port=5000,
        debug=False,
        allow_unsafe_werkzeug=True,
        use_reloader=False,
    )
