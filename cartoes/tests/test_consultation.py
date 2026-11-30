from datetime import datetime, timezone
from contextlib import nullcontext
from decimal import Decimal
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from resumos_cartoes import consultation
from resumos_cartoes.models import Recipient, Report


class ConsultationTests(TestCase):
    def setUp(self):
        self.a = Recipient('Pessoa A', 'Pessoa A', None, True, '12025550101')
        self.b = Recipient('Pessoa B', 'Pessoa B', None, True, '12025550102')
        self.settings = SimpleNamespace(recipients=(self.a, self.b), whatsapp_consultation_sheets=('Pessoa A', 'Pessoa B'), input_source='drive')

    def test_only_matching_recipient_is_parsed_and_rendered(self):
        report = Report('black', '2026-11', self.a, (), (Decimal('5'),), 'Titular')
        with patch.object(consultation, 'current_month', return_value='2026-11'), \
             patch.object(consultation, 'drive_workbook_snapshot', return_value=(b'fake', '2026-11-24T20:30:00Z')), \
             patch.object(consultation, 'read_reports', return_value=[report]) as parser, \
             patch.object(consultation, 'render_image') as renderer:
            image = Path('unused.png')
            caption = consultation.prepare(self.settings, self.a.whatsapp, 'black', '2026-11', image)
            self.assertIn('24/11/2026 às 17h30', caption)
            self.assertIn('Fatura parcial', caption)
            self.assertNotIn('Pessoa B', caption)
            self.assertEqual(parser.call_args.kwargs['only_sheet'], self.a.sheet)
            renderer.assert_called_once_with(report, image)

    def test_unknown_disabled_and_unenrolled_do_not_read_drive(self):
        self.settings.whatsapp_consultation_sheets = ('Pessoa A',)
        with patch.object(consultation, 'drive_workbook_snapshot') as drive:
            for number in (self.b.whatsapp, '12025550999', '12025550101@lid'):
                self.assertIsNone(consultation.prepare(self.settings, number, 'latam', '2026-11', Path('unused.png')))
            self.settings.recipients = (Recipient('Pessoa A', 'Pessoa A', None, False, self.a.whatsapp), self.b)
            self.assertIsNone(consultation.prepare(self.settings, self.a.whatsapp, 'latam', '2026-11', Path('unused.png')))
            drive.assert_not_called()

    def test_timestamp_does_not_fall_back_to_current_time(self):
        self.assertIn('não confirmada', consultation.update_label(None))
        self.assertIn('não confirmada', consultation.update_label('2026-11-24T20:30:00'))

    def test_current_month_uses_brasilia(self):
        self.assertEqual(consultation.current_month(datetime(2026, 12, 1, 1, tzinfo=timezone.utc)), '2026-11')

    def test_mismatched_report_is_not_rendered(self):
        wrong = Report('black', '2026-09', self.b, (), (), 'Titular')
        with patch.object(consultation, 'current_month', return_value='2026-11'), \
             patch.object(consultation, 'drive_workbook_snapshot', return_value=(b'fake', None)), \
             patch.object(consultation, 'read_reports', return_value=[wrong]), \
             patch.object(consultation, 'render_image') as renderer:
            with self.assertRaises(ValueError):
                consultation.prepare(self.settings, self.a.whatsapp, 'black', '2026-09', Path('unused.png'))
            renderer.assert_not_called()


class GatewayTests(IsolatedAsyncioTestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / 'plugins/cartoes_consulta/__init__.py'
        spec = importlib.util.spec_from_file_location('consultation_hook', path)
        assert spec is not None and spec.loader is not None
        self.plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.plugin)
        self.adapter = SimpleNamespace(send_image_file=AsyncMock())
        self.platform = SimpleNamespace(value='whatsapp')
        self.source = SimpleNamespace(platform=self.platform, chat_type='dm', profile=None,
                                      chat_id='987654321@lid', user_id='12025550101@s.whatsapp.net',
                                      _transport_adapter_ref=lambda: self.adapter)
        self.event = SimpleNamespace(source=self.source, text='minha fatura black 2026-11',
                                     message_type=SimpleNamespace(value='text'), media_urls=[],
                                     raw_message={'senderId': self.source.user_id, 'chatId': self.source.chat_id, 'isGroup': False})
        self.gateway = SimpleNamespace(_delivery_adapter_for=lambda source: self.adapter)

    async def test_direct_reply_uses_origin_chat_not_supplied_phone(self):
        def prepare(number, card, month, image):
            image.write_bytes(b'\x89PNG\r\n\x1a\n')
            return 'Legenda de teste'
        with patch.object(self.plugin, '_prepare', side_effect=prepare) as worker:
            result = await self.plugin.handle(event=self.event, gateway=self.gateway)
        self.assertEqual(result['action'], 'skip')
        self.assertEqual(worker.call_args.args[:3], ('12025550101', 'black', '2026-11'))
        args = self.adapter.send_image_file.await_args
        self.assertEqual(args.args[0], '987654321@lid')
        self.assertEqual(args.kwargs['caption'], 'Legenda de teste')
        self.assertFalse(Path(args.args[1]).exists())

    async def test_group_third_party_selector_and_unverified_lid_do_not_run_worker(self):
        with patch.object(self.plugin, '_prepare') as worker:
            self.source.chat_type = 'group'
            await self.plugin.handle(event=self.event, gateway=self.gateway)
            self.source.chat_type = 'dm'
            self.event.text = 'minha fatura black Pessoa B'
            await self.plugin.handle(event=self.event, gateway=self.gateway)
            self.event.text = 'minha fatura black'
            self.source.user_id = '12025550101@lid'
            self.event.raw_message['senderId'] = self.source.user_id
            await self.plugin.handle(event=self.event, gateway=self.gateway)
            worker.assert_not_called()
        self.adapter.send_image_file.assert_not_awaited()

    async def test_event_without_trusted_transport_cannot_run_worker(self):
        del self.source._transport_adapter_ref
        with patch.object(self.plugin, '_prepare') as worker:
            self.assertEqual((await self.plugin.handle(event=self.event, gateway=self.gateway))['action'], 'skip')
            worker.assert_not_called()

    async def test_without_authorized_report_does_not_reply(self):
        with patch.object(self.plugin, '_prepare', return_value=None):
            self.assertEqual((await self.plugin.handle(event=self.event, gateway=self.gateway))['action'], 'skip')
        self.adapter.send_image_file.assert_not_awaited()

    def test_notice_cooldown_uses_aliases_and_preserves_other_channels(self):
        stamps = {'whatsapp:alternate': 10, 'email:other': 1}
        store = SimpleNamespace(_locked=nullcontext, _decline_stamp_path=lambda: None,
                                _load_json=lambda _: stamps.copy(),
                                _save_json=lambda _, data: stamps.update(data))
        with patch.object(self.plugin.time, 'time', return_value=10 + 5 * 3600 - 1):
            self.assertFalse(self.plugin._claim_notice(store, {'whatsapp:alternate', 'whatsapp:phone'}, 86400))
        with patch.object(self.plugin.time, 'time', return_value=10 + 5 * 3600):
            self.assertTrue(self.plugin._claim_notice(store, {'whatsapp:alternate', 'whatsapp:phone'}, 86400))
            self.assertFalse(self.plugin._claim_notice(store, {'whatsapp:phone'}, 86400))
        self.assertEqual(stamps['email:other'], 1)

    async def test_ordinary_unapproved_dm_gets_fixed_notice_but_owner_and_groups_do_not(self):
        self.event.text = 'bom dia'
        self.adapter.send = AsyncMock()
        self.gateway._is_user_authorized_for_source = lambda source: False
        self.gateway._get_unauthorized_dm_behavior = lambda *a, **kw: 'decline'
        self.gateway._pairing_store_for = lambda source: object()
        self.gateway.config = SimpleNamespace(unauthorized_dm_decline_message='Oi!\n\nAviso de teste.')
        with patch.object(self.plugin, '_reserve_notice', return_value=True), \
             patch.object(self.plugin, '_is_pilot', return_value=False):
            self.assertEqual((await self.plugin.handle(event=self.event, gateway=self.gateway))['action'], 'skip')
            self.gateway._is_user_authorized_for_source = lambda source: True
            self.assertIsNone(await self.plugin.handle(event=self.event, gateway=self.gateway))
            self.gateway._is_user_authorized_for_source = lambda source: False
            self.source.chat_type = 'group'
            self.assertIsNone(await self.plugin.handle(event=self.event, gateway=self.gateway))
        self.adapter.send.assert_awaited_once_with(self.source.chat_id, 'Oi!\n\nAviso de teste.')

    async def test_pilot_guidance_requires_verified_phone_and_open_notice_window(self):
        self.event.text = 'bom dia'
        self.adapter.send = AsyncMock()
        self.gateway._is_user_authorized_for_source = lambda source: False
        self.gateway._get_unauthorized_dm_behavior = lambda *a, **kw: 'decline'
        self.gateway._pairing_store_for = lambda source: object()
        self.gateway.config = SimpleNamespace(unauthorized_dm_decline_message='Aviso geral')
        with patch.object(self.plugin, '_reserve_notice', side_effect=(False, True, True)), \
             patch.object(self.plugin, '_is_pilot', return_value=True) as enrolled:
            await self.plugin.handle(event=self.event, gateway=self.gateway)
            self.adapter.send.assert_not_awaited()
            await self.plugin.handle(event=self.event, gateway=self.gateway)
            self.assertIn('minha fatura black', self.adapter.send.await_args.args[1])
            self.source.user_id = self.source.chat_id
            self.event.raw_message['senderId'] = self.source.user_id
            await self.plugin.handle(event=self.event, gateway=self.gateway)
            self.assertEqual(self.adapter.send.await_args.args[1], 'Aviso geral')
            enrolled.assert_called_once_with('12025550101')
