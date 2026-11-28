"""Text-only WhatsApp delivery using the configured Hermes gateway."""

from collections.abc import Callable
import json
from pathlib import Path
import re
import shutil
import subprocess
from uuid import uuid4

from .config import Settings
from .errors import ReportError
from .ledger import Ledger, delivery_path
from .locking import run_lock
from .models import Report
from .rendering import render_text


def _hermes_executable() -> str:
    executable = shutil.which('hermes') or shutil.which(str(Path.home() / '.local/bin/hermes'))
    if not executable:
        raise ReportError('Comando hermes não encontrado para envio por WhatsApp.')
    return executable


def send_text(number: str, text: str, executable: str) -> str:
    # The CLI interprets MEDIA directives even on stdin. Workbook cells must
    # never be able to request local file attachments.
    text = re.sub(r'media\s*:', lambda m: m[0][:-1] + '：', text, flags=re.IGNORECASE)
    text = text.replace('[[', '[［')
    result = subprocess.run(
        [executable, 'send', '--json', '--to', f'whatsapp:{number}@s.whatsapp.net', '--file', '-'],
        input=text, encoding='utf-8', capture_output=True, timeout=60, check=False,
    )
    if result.returncode:
        raise ReportError('Hermes não confirmou o envio por WhatsApp.')
    response = json.loads(result.stdout)
    message_id = response.get('message_id')
    if response.get('success') is not True or response.get('error') or not isinstance(message_id, str) or not message_id:
        raise ReportError('Hermes não retornou um ID de mensagem do WhatsApp.')
    return message_id


def send_reports(reports: list[Report], settings: Settings, source_hash: str,
                 *, sender: Callable[[str, str, str], str] | None = None) -> tuple[int, int, int]:
    pending = [r for r in reports if r.recipient.whatsapp]
    without_number = len(reports) - len(pending)
    if not pending:
        return 0, 0, without_number
    sent = skipped = 0
    with run_lock(settings.state_dir):
        ledger = Ledger(delivery_path(settings, 'whatsapp'), 'WhatsApp')
        try:
            eligible = []
            for report in pending:
                prior = ledger.get(report)
                if prior and prior['status'] == 'unknown':
                    raise ReportError(f'Envio por WhatsApp para {report.recipient.sheet} tem resultado incerto. Confira o histórico antes de repetir.')
                if prior and prior['status'] == 'sent':
                    skipped += 1
                else:
                    eligible.append(report)
            if not eligible:
                return 0, skipped, without_number
            executable = _hermes_executable()
            for report in eligible:
                number = report.recipient.whatsapp
                body = render_text(report)
                ledger.claim(report, uuid4().hex, source_hash, target='***' + number[-4:])
                try:
                    message_id = (sender or send_text)(number, body, executable)
                except Exception as exc:
                    # Non-zero exit or timeout may still mean Hermes sent the message.
                    ledger.finish(report, 'unknown', type(exc).__name__)
                    raise ReportError(f'Envio por WhatsApp para {report.recipient.sheet} sem confirmação. Confira o WhatsApp antes de repetir.') from exc
                ledger.finish(report, 'sent', message_id=message_id)
                sent += 1
        finally:
            ledger.close()
    return sent, skipped, without_number
