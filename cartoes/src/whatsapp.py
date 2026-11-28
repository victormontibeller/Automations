"""Render the email HTML locally and deliver it as a WhatsApp image."""

import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

from .config import Settings
from .errors import ReportError
from .ledger import Ledger, delivery_path
from .locking import run_lock
from .models import Report
from .rendering import render_html


def _hermes_executable() -> str:
    executable = shutil.which('hermes') or shutil.which(str(Path.home() / '.local/bin/hermes'))
    if not executable:
        raise ReportError('Comando hermes não encontrado para envio por WhatsApp.')
    return executable


def render_image(report: Report, image: Path, *, test: bool = False) -> None:
    render_html_image(render_html(report), image, test=test)


def render_html_image(html: str, image: Path, *, test: bool = False) -> None:
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError as exc:
        raise ReportError('Instale resumos-cartoes[whatsapp] para gerar a imagem.') from exc
    if test:
        banner = '<p style="background:#fff2cc;padding:12px;font-weight:bold;">TESTE — envio de conferência; não pague novamente.</p>'
        html = html.replace('\n<table role="presentation"', '\n' + banner + '\n<table role="presentation"', 1)
    try:
        with sync_playwright() as browser_tools:
            browser = browser_tools.chromium.launch(timeout=30_000)
            try:
                page = browser.new_page(viewport={'width': 768, 'height': 1}, device_scale_factor=2,
                                        java_script_enabled=False, offline=True)
                page.set_content(html, timeout=15_000)
                page.screenshot(path=image, full_page=True, timeout=30_000)
            finally:
                browser.close()
    except Error as exc:
        raise ReportError('Não foi possível gerar a imagem do resumo. Verifique o Chromium do Playwright.') from exc


def send_image(number: str, image: Path, executable: str) -> str:
    result = subprocess.run(
        [executable, 'send', '--json', '--to', f'whatsapp:{number}@s.whatsapp.net', '--file', '-'],
        input=f'MEDIA:{image}', encoding='utf-8', capture_output=True, timeout=135, check=False,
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
        render_image(report, image, test=True)
        return send_image(number, image, executable)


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
                    render_image(report, image, test=False)
                    ledger.claim(report, uuid4().hex, source_hash, target='***' + number[-4:])
                    try:
                        message_id = send_image(number, image, executable)
                    except Exception as exc:
                        # Non-zero exit or timeout may still mean Hermes sent the message.
                        ledger.finish(report, 'unknown', type(exc).__name__)
                        raise ReportError(f'Envio por WhatsApp para {report.recipient.sheet} sem confirmação. Confira o WhatsApp antes de repetir.') from exc
                    ledger.finish(report, 'sent', message_id=message_id)
                    sent += 1
        finally:
            ledger.close()
    return sent, skipped, without_number
