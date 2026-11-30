"""Handle only the card consultation command; never grant gateway access."""
import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time

_COMMAND = re.compile(r'minha fatura (black|latam)(?: ([0-9]{4}-[0-9]{2}))?', re.ASCII | re.IGNORECASE)
_PHONE = re.compile(r'([1-9][0-9]{7,14})@s\.whatsapp\.net')
_LID = re.compile(r'[0-9]{1,20}@lid')
_SKIP = {'action': 'skip', 'reason': 'cartoes_consulta'}
_NOTICE_SKIP = {'action': 'skip', 'reason': 'whatsapp_access_notice'}
_NOTICE_SECONDS = 5 * 3600
_busy = False
_next_request = 0.0


def _prepare(number, card, month, image):
    home = Path.home()
    project = home / 'Projetos/Automations/cartoes'
    env = os.environ.copy()
    libs = home / '.local/share/automations/cartoes/chromium-libs'
    if libs.is_dir():
        env['LD_LIBRARY_PATH'] = os.pathsep.join(filter(None, (str(libs), env.get('LD_LIBRARY_PATH'))))
    result = subprocess.run(
        [str(project / '.venv/bin/python'), '-I', '-m', 'resumos_cartoes.consultation',
         str(project / 'config.json'), str(image)],
        input=json.dumps({'number': number, 'card': card, 'month': month}),
        text=True, encoding='utf-8', stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=env, timeout=45, check=True,
    )
    response = json.loads(result.stdout)
    if response.get('status') == 'ready' and isinstance(response.get('caption'), str):
        return response['caption']
    return None


def _claim_notice(store, keys, retention_seconds):
    if not keys:
        return False
    # Reuse Hermes's persistent stamps and lock so the change also respects
    # notices sent before deployment, including known aliases of a sender.
    with store._locked():
        path = store._decline_stamp_path()
        stamps = store._load_json(path)
        now = time.time()
        def recent(value):
            return isinstance(value, (int, float)) and now - value < _NOTICE_SECONDS
        if any(recent(stamps.get(k)) for k in keys):
            return False
        # Retain the native window for old stamps in case the plugin is disabled.
        stamps = {k: v for k, v in stamps.items() if not k.startswith('whatsapp:')
                  or (isinstance(v, (int, float)) and now - v < retention_seconds)}
        stamps.update(dict.fromkeys(keys, now))
        store._save_json(path, stamps)
        return True


def _reserve_notice(store, user_id):
    from gateway.pairing import DECLINE_DEDUPE_SECONDS, _user_id_aliases

    keys = {f'whatsapp:{alias}' for alias in _user_id_aliases('whatsapp', user_id)}
    return _claim_notice(store, keys, DECLINE_DEDUPE_SECONDS)


async def _access_notice(event, gateway):
    source = event.source
    raw = event.raw_message
    if (source.chat_type != 'dm' or getattr(source, 'is_bot', False)
            or not isinstance(raw, dict) or raw.get('isGroup') is not False or raw.get('fromOwner')
            or raw.get('chatId') != source.chat_id or raw.get('senderId') != source.user_id
            or not (_PHONE.fullmatch(source.chat_id or '') or _LID.fullmatch(source.chat_id or ''))
            or not (_PHONE.fullmatch(source.user_id or '') or _LID.fullmatch(source.user_id or ''))):
        return None
    try:
        if gateway._is_user_authorized_for_source(source):
            return None
        if gateway._get_unauthorized_dm_behavior(source.platform, profile=source.profile) != 'decline':
            return None
        adapter = gateway._delivery_adapter_for(source)
        ref = getattr(source, '_transport_adapter_ref', None)
        if not adapter or not callable(ref) or ref() is not adapter:
            return None
        text = (gateway.config.unauthorized_dm_decline_message or '').strip()
        if not text:
            return None
    except Exception:
        return None  # Native authorization remains authoritative.
    try:
        store = gateway._pairing_store_for(source)
        if store and await asyncio.to_thread(_reserve_notice, store, source.user_id):
            await adapter.send(source.chat_id, text)
    except Exception:
        pass  # A send may already have happened; do not emit a second notice.
    return _NOTICE_SKIP


async def handle(*, event, gateway, **_):
    global _busy, _next_request
    source = event.source
    if getattr(source.platform, 'value', None) != 'whatsapp' or source.profile not in (None, 'default'):
        return None
    text = event.text or ''
    match = _COMMAND.fullmatch(text.strip()) if len(text) <= 80 else None
    if not match or source.chat_type != 'dm' or getattr(event.message_type, 'value', None) != 'text' or event.media_urls:
        return await _access_notice(event, gateway)

    # The bridge supplies a phone JID only when WhatsApp exposed a phone identity.
    # Never treat the numeric portion of a LID as a telephone number. The LID is
    # permitted only as the return chat, independently attested by the same event.
    raw = event.raw_message
    phone = _PHONE.fullmatch(source.user_id or '')
    chat = source.chat_id or ''
    if (not isinstance(raw, dict) or raw.get('isGroup') is not False or raw.get('fromOwner') or getattr(source, 'is_bot', False)
            or raw.get('chatId') != chat or raw.get('senderId') != source.user_id
            or not phone or not (chat == source.user_id or _LID.fullmatch(chat))):
        return _SKIP
    now = time.monotonic()
    if _busy or now < _next_request:
        return _SKIP
    _busy = True
    _next_request = now + 3
    try:
        adapter = gateway._delivery_adapter_for(source)
        transport_ref = getattr(source, '_transport_adapter_ref', None)
        if adapter is None or transport_ref is None or transport_ref() is not adapter:
            return _SKIP
        with TemporaryDirectory(prefix='cartoes-consulta-') as folder:
            image = Path(folder) / 'fatura.png'
            caption = await asyncio.to_thread(_prepare, phone[1], match[1].lower(), match[2], image)
            if caption and image.is_file():
                await adapter.send_image_file(chat, str(image), caption=caption)
    except Exception:
        # Do not log the request or forward financial data to a model/session.
        pass
    finally:
        _busy = False
    return _SKIP


def register(ctx):
    ctx.register_hook('pre_gateway_dispatch', handle)
