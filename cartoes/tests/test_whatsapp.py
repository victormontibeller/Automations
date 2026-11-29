"""WhatsApp configuration and delivery using only fictitious data."""
import json
from decimal import Decimal
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
import tempfile
import unittest
from unittest.mock import patch

from resumos_cartoes import config, service, whatsapp
from resumos_cartoes.errors import ReportError
from resumos_cartoes.ledger import Ledger, delivery_path
from resumos_cartoes.models import Report


class WhatsAppTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'config.json'
        self.data = {'input_source': 'local', 'whatsapp_enabled': True, 'owner_name': 'Titular',
                     'recipients': [{'sheet': 'Pessoa01', 'participant': 'Pessoa01',
                                     'email': 'person@example.com', 'whatsapp': '+55 11 90000-0001'}]}
        self.save()

    def save(self):
        self.path.write_text(json.dumps(self.data), encoding='utf-8')

    def test_loads_and_normalizes_whatsapp_destination(self):
        settings = config.load_settings(self.path)
        self.assertTrue(settings.whatsapp_enabled)
        self.assertEqual(settings.recipients[0].whatsapp, '5511900000001')

    def test_duplicate_numbers_rejected_after_normalization(self):
        self.data['recipients'].append({'sheet': 'Pessoa02', 'participant': 'Pessoa02',
                                        'whatsapp': '+5511900000001'})
        self.save()
        with self.assertRaisesRegex(ReportError, 'duplicado'):
            config.load_settings(self.path)

    def test_image_transport_passes_only_explicit_private_destination(self):
        number = '5511900000001'
        result = CompletedProcess([], 0, '{"success":true,"message_id":"fake-id"}', '')
        image = self.path.parent / 'report.png'
        image.touch()
        with patch.object(whatsapp.subprocess, 'run', return_value=result) as process:
            self.assertEqual(whatsapp.send_image(number, image, 'fake-hermes', caption='Olá!'), 'fake-id')
            args, kwargs = process.call_args
            self.assertEqual(args[0], ['fake-hermes', 'send', '--json', '--to',
                                      f'whatsapp:{number}@s.whatsapp.net', '--file', '-'])
            self.assertEqual(kwargs['input'], f'Olá!\n\nMEDIA:{image}')

    def test_cli_skip_is_not_delivery_confirmation(self):
        result = CompletedProcess([], 0, '{"skipped":true}', '')
        with patch.object(whatsapp.subprocess, 'run', return_value=result):
            with self.assertRaisesRegex(ReportError, 'não retornou'):
                whatsapp.send_image('5511900000001', self.path.parent / 'report.png', 'fake-hermes', caption='Olá!')

    def test_rejects_caption_that_would_split_the_message(self):
        with patch.object(whatsapp.subprocess, 'run') as process:
            with self.assertRaisesRegex(ReportError, 'legenda'):
                whatsapp.send_image('5511900000001', self.path.parent / 'report.png', 'fake-hermes', caption='A' * 4097)
            process.assert_not_called()

    def test_missing_number_does_not_connect(self):
        self.data['recipients'][0].pop('whatsapp')
        self.save()
        settings = config.load_settings(self.path)
        report = Report('latam', '2026-09', settings.recipients[0], (), (Decimal('-1.00'),))
        with patch.object(whatsapp, '_hermes_executable') as executable:
            self.assertEqual(whatsapp.send_reports([report], settings, 'fake-hash'), (0, 0, 1))
            executable.assert_not_called()

    def test_timeout_is_recorded_and_blocks_automatic_retry(self):
        settings = config.load_settings(self.path)
        report = Report('latam', '2026-09', settings.recipients[0], (), (Decimal('-1.00'),))
        with patch.object(whatsapp, '_hermes_executable', return_value='fake-hermes'), \
             patch.object(whatsapp, 'render_image'), \
             patch.object(whatsapp, 'send_image', side_effect=TimeoutExpired('fake-hermes', 60)) as sender:
            with self.assertRaisesRegex(ReportError, 'sem confirmação'):
                whatsapp.send_reports([report], settings, 'fake-hash')
            with self.assertRaisesRegex(ReportError, 'incerto'):
                whatsapp.send_reports([report], settings, 'fake-hash')
            sender.assert_called_once()
        history = Ledger(delivery_path(settings, 'whatsapp'), 'WhatsApp')
        try:
            record = history.get(report)
            self.assertEqual(record['status'], 'unknown')
            self.assertNotEqual(record['recipient'], settings.recipients[0].whatsapp)
        finally:
            history.close()
        self.assertFalse(delivery_path(settings, 'gmail').exists())

    def test_enabled_delivery_sends_both_but_email_test_does_not_send_whatsapp(self):
        report = Report('black', '2026-09', config.load_settings(self.path).recipients[0],
                        (), (Decimal('-1.00'),), 'Titular')
        with patch.object(service, 'input_workbook_bytes', return_value=b'fixture'), \
             patch.object(service.workbook, 'read_reports', return_value=[report]), \
             patch.object(service.delivery, 'send_reports', return_value=(1, 0)) as email, \
             patch('resumos_cartoes.whatsapp._hermes_executable', return_value='fake-hermes'), \
             patch.object(whatsapp, 'render_image') as renderer, \
             patch.object(whatsapp, 'send_image', return_value='fake-id') as sender:
            self.assertEqual(service.run(self.path, card='black', requested_month='2026-09',
                                         send=True, test_to='test@example.com'), 0)
            sender.assert_not_called()
            self.assertEqual(service.run(self.path, card='black', requested_month='2026-09', send=True), 0)
            self.assertEqual(service.run(self.path, card='black', requested_month='2026-09', send=True), 0)
            self.assertEqual(email.call_count, 3)
            sender.assert_called_once()
            args = sender.call_args.args
            self.assertEqual(args[0], '5511900000001')
            self.assertEqual(args[1].suffix, '.png')
            renderer.assert_called_once_with(report, args[1])
            sender.assert_called_once_with(args[0], args[1], 'fake-hermes', caption=whatsapp.report_caption(report))
            self.assertIn('Olá, Pessoa01!', sender.call_args.kwargs['caption'])
            self.assertNotIn('TOTAL GERAL', sender.call_args.kwargs['caption'])

    def test_manual_image_test_sends_only_selected_whatsapp_and_leaves_no_ledger(self):
        settings = config.load_settings(self.path)
        report = Report('black', '2026-09', settings.recipients[0], (), (Decimal('-1.00'),), 'Titular')
        with patch.object(service, 'input_workbook_bytes', return_value=b'fixture'), \
             patch.object(service.workbook, 'read_reports', return_value=[report]), \
             patch.object(service.delivery, 'send_reports') as email, \
             patch.object(whatsapp, '_hermes_executable', return_value='fake-hermes'), \
             patch.object(whatsapp, 'render_image') as renderer, \
             patch.object(whatsapp, 'send_image', return_value='fake-id') as sender:
            self.assertEqual(service.run(self.path, card='black', requested_month='2026-09',
                                         recipient='Pessoa01', test_whatsapp=True), 0)
            email.assert_not_called()
            sender.assert_called_once()
            renderer.assert_called_once_with(report, sender.call_args.args[1])
            self.assertTrue(sender.call_args.kwargs['caption'].startswith('TESTE'))
        self.assertFalse(delivery_path(settings, 'whatsapp').exists())
