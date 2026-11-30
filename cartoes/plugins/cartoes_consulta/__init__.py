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


async def handle(*, event, gateway, **_):
    global _busy, _next_request
    source = event.source
    if getattr(source.platform, 'value', None) != 'whatsapp' or source.profile not in (None, 'default'):
        return None
    text = event.text or ''
    match = _COMMAND.fullmatch(text.strip()) if len(text) <= 80 else None
    if not match or source.chat_type != 'dm' or getattr(event.message_type, 'value', None) != 'text' or event.media_urls:
        return None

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
