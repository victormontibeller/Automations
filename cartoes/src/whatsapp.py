"""Deliver the email's table and caption together as one WhatsApp image message."""

import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

from .config import Settings
from .errors import ReportError
from .ledger import Ledger, delivery_path
from .locking import run_lock
from .models import Report
from .rendering import balance_status, greeting_paragraphs, render_html

MAX_CAPTION_LENGTH = 4096


def _hermes_executable() -> str:
    executable = shutil.which('hermes') or shutil.which(str(Path.home() / '.local/bin/hermes'))
    if not executable:
        raise ReportError('Comando hermes não encontrado para envio por WhatsApp.')
    return executable


def report_caption(report: Report, *, test: bool = False) -> str:
    *intro, closing = greeting_paragraphs(report)
    paragraphs = [*intro, balance_status(report), report.payment_footer, closing]
    if test:
        paragraphs.insert(0, 'TESTE — envio de conferência; não pague novamente.')
    return '\n\n'.join(p for p in paragraphs if p)


def render_image(report: Report, image: Path) -> None:
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError as exc:
        raise ReportError('Instale resumos-cartoes[whatsapp] para gerar a imagem.') from exc

    try:
        with sync_playwright() as browser_tools:
            browser = browser_tools.chromium.launch(timeout=30_000)
            try:
                page = browser.new_page(viewport={'width': 768, 'height': 1}, device_scale_factor=2,
                                        java_script_enabled=False, offline=True)
                page.set_content(render_html(report), timeout=15_000)
                page.locator('table[aria-label="Gastos do cartão"]').screenshot(path=image, timeout=30_000)
            finally:
                browser.close()
    except Error as exc:
        raise ReportError('Não foi possível gerar a imagem do resumo. Verifique o Chromium do Playwright.') from exc


def send_image(number: str, image: Path, executable: str, *, caption: str) -> str:
    caption = caption.strip()
    if not caption or len(caption.encode('utf-16-le')) // 2 > MAX_CAPTION_LENGTH:
        raise ReportError('A legenda não cabe em uma única mensagem de WhatsApp.')
    # Only the generated PNG can become an attachment, not text from settings.
    caption = re.sub(r'media\s*:', lambda m: m[0][:-1] + '：', caption, flags=re.IGNORECASE).replace('[[', '[［')
    media_tag = f'MEDIA:"{image}"' if any(c.isspace() for c in str(image)) else f'MEDIA:{image}'
    result = subprocess.run(
        [executable, 'send', '--json', '--to', f'whatsapp:{number}@s.whatsapp.net', '--file', '-'],
        input=f'{caption}\n\n{media_tag}', encoding='utf-8', capture_output=True, timeout=135, check=False,
    )
    if result.returncode:
        raise ReportError('Hermes não confirmou o envio por WhatsApp.')
    response = json.loads(result.stdout)
    message_id = response.get('message_id')
    if response.get('success') is not True or response.get('error') or not isinstance(message_id, str) or not message_id:
        raise ReportError('Hermes não retornou um ID de mensagem do WhatsApp.')
    return message_id


def send_test(report: Report) -> str:
    number = report.recipient.whatsapp
    if not number:
        raise ReportError('Destinatário sem número de WhatsApp cadastrado.')
    if not report.owner_name or report.owner_name == '[seu nome]':
        raise ReportError('Preencha owner_name antes de enviar um resumo.')
    executable = _hermes_executable()
    with TemporaryDirectory(prefix='cartoes-whatsapp-') as folder:
        image = Path(folder) / 'resumo.png'
        render_image(report, image)
        return send_image(number, image, executable, caption=report_caption(report, test=True))


def send_reports(reports: list[Report], settings: Settings, source_hash: str) -> tuple[int, int, int]:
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
                assert number is not None
                with TemporaryDirectory(prefix='cartoes-whatsapp-') as folder:
                    image = Path(folder) / 'resumo.png'
                    render_image(report, image)
                    ledger.claim(report, uuid4().hex, source_hash, target='***' + number[-4:])
                    try:
                        message_id = send_image(number, image, executable, caption=report_caption(report))
                    except Exception as exc:
                        # Non-zero exit or timeout may still mean Hermes sent the message.
                        ledger.finish(report, 'unknown', type(exc).__name__)
                        raise ReportError(f'Envio por WhatsApp para {report.recipient.sheet} sem confirmação. Confira o WhatsApp antes de repetir.') from exc
                    ledger.finish(report, 'sent', message_id=message_id)
                    sent += 1
        finally:
            ledger.close()
    return sent, skipped, without_number
