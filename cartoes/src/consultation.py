"""Read-only WhatsApp consultation worker. Invoked locally by the gateway plugin."""
from datetime import datetime
from io import BytesIO
import json
from pathlib import Path
import re
import sys

from .config import Settings, load_settings
from .drive import drive_workbook_snapshot
from .scheduling import CARDS, ZONE, validate_month
from .whatsapp import MAX_CAPTION_LENGTH, render_image, report_caption
from .workbook import read_reports


def current_month(now: datetime | None = None) -> str:
    return (now or datetime.now(ZONE)).astimezone(ZONE).strftime('%Y-%m')


def update_label(value: str | None) -> str:
    try:
        modified = datetime.fromisoformat(value or '')
        if modified.tzinfo is not None:
            return modified.astimezone(ZONE).strftime('Última atualização do arquivo no Drive: %d/%m/%Y às %Hh%M (Brasília).')
    except (ValueError, OverflowError):
        pass
    return 'Última atualização do arquivo no Drive: não confirmada.'


def prepare(settings: Settings, number: str, card: str, month: str | None, image: Path) -> str | None:
    if not re.fullmatch(r'[1-9][0-9]{7,14}', number):
        return None
    recipients = [r for r in settings.recipients if r.enabled and r.whatsapp == number]
    if len(recipients) != 1 or recipients[0].sheet not in settings.whatsapp_consultation_sheets:
        return None
    recipient = recipients[0]
    if settings.input_source != 'drive' or card not in CARDS:
        raise ValueError('Unsupported consultation source or card')
    month = validate_month(month if month is not None else current_month())
    if month > current_month():
        raise ValueError('Future reference month')
    content, modified = drive_workbook_snapshot(settings, month)
    [report] = read_reports(BytesIO(content), settings, card, month, only_sheet=recipient.sheet)
    if report.recipient != recipient or report.month != month or report.card != card:
        raise ValueError('Report does not match the authorized selection')
    caption = '\n\n'.join((f'Fatura parcial — Cartão {card.upper()} | {month[5:]}/{month[:4]}',
                           update_label(modified), 'Os valores podem mudar até o fechamento.',
                           report_caption(report)))
    if len(caption.encode('utf-16-le')) // 2 > MAX_CAPTION_LENGTH:
        raise ValueError('Caption too long')
    render_image(report, image)
    return caption


def main() -> int:
    try:
        config_path, image = map(Path, sys.argv[1:])
        request = json.loads(sys.stdin.read(2048))
        caption = prepare(load_settings(config_path), request['number'], request['card'], request['month'], image)
        result = {'status': 'ready', 'caption': caption} if caption else {'status': 'unavailable'}
    except Exception:
        # Do not print account, file or workbook diagnostics to the gateway/chat.
        result = {'status': 'unavailable'}
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
