# -*- coding: utf-8 -*-
"""Tester för mail-ai-prompt — verktygsytan, AUTO-signeringen och rutten.

Tre lager bevakas:
  1. Verktygen gör rätt sak mot en IMAP-dubbel (läs, flagga, flytta, svara,
     kalender) — och risknivån är aldrig `destructive` (som PermissionEngine
     nekar i AUTO).
  2. Signerad AUTO: `_auto_approve_is_signed` är True i körningen och
     verktygen passerar `PermissionEngine.evaluate()` i AUTO-läge.
  3. Rutten: tom prompt och tomt urval avvisas; ett urval påverkar bara
     användarens egen brevlåda (UID:na är adresser i den).
"""

import asyncio
import json
from unittest.mock import MagicMock, patch

from odoo.tests.common import TransactionCase, tagged

from odoo.addons.ai_agent_core.core.permission import (
    PermissionEngine, PermissionMode,
)


def _fake_imap_conn(uid=42, flags=r'\Seen \Flagged Work',
                    body=b'Subject: Test\r\nFrom: Anna <anna@example.com>\r\n'
                         b'Message-ID: <m42@example.com>\r\n\r\nHej!'):
    """Minimal IMAP-dubbel för de anrop verktygen gör."""
    fake = MagicMock()
    fake.select.return_value = ('OK', [b'1'])
    fake.login.return_value = ('OK', [b'logged in'])
    fake.append.return_value = ('OK', [b'[APPENDUID 1 77]'])

    def _uid(cmd, *args):
        if cmd == 'FETCH':
            head = ('%d (UID %d FLAGS (%s) RFC822 {1}'
                    % (uid, uid, flags)).encode()
            return ('OK', [(head, body)])
        if cmd == 'STORE':
            return ('OK', [b'ok'])
        if cmd == 'MOVE':
            return ('OK', [b'ok'])
        return ('OK', [b''])
    fake.uid.side_effect = _uid
    return fake


@tagged('post_install', '-at_install')
class TestMailAiToolRecords(TransactionCase):
    """2.1/2.3: ai.tool-posten finns, och dess risknivå släpps i AUTO."""

    def test_tools_exist_with_handlers(self):
        """Alla sex verktyg ska finnas som ai.tool-poster."""
        names = [
            'mail_read_body', 'mail_set_flag', 'mail_move',
            'mail_reply', 'mail_send',
            'calendar_find_slot', 'calendar_create_event',
        ]
        tools = self.env['ai.tool'].search([('name', 'in', names)])
        self.assertEqual(
            sorted(tools.mapped('name')), sorted(names),
            'saknade ai.tool-poster: %s'
            % (set(names) - set(tools.mapped('name'))))

    def test_no_tool_is_destructive(self):
        """`destructive` → EXTERNAL, som PermissionEngine nekar i AUTO.

        Prompt-dialogen kör med signerad AUTO (prompten är mandatet), så en
        `destructive`-verktyg hade gjort körningen tyst oförmögen att göra
        det användaren bad om.
        """
        names = [
            'mail_read_body', 'mail_set_flag', 'mail_move',
            'mail_reply', 'mail_send',
            'calendar_find_slot', 'calendar_create_event',
        ]
        tools = self.env['ai.tool'].search([('name', 'in', names)])
        bad = tools.filtered(lambda t: t.risk_level in ('destructive',
                                                        'execute'))
        self.assertFalse(
            bad, 'verktyg med risk %s kan inte köras i AUTO: %s'
            % (bad.mapped('risk_level'), bad.mapped('name')))

    def test_permission_engine_allows_the_mail_tools_in_auto(self):
        """2.2: AUTO släpper igenom dem — inget hårt stopp."""
        engine = PermissionEngine(mode=PermissionMode.AUTO)
        for name in ('mail_read_body', 'mail_set_flag', 'mail_move',
                     'mail_reply', 'mail_send',
                     'calendar_find_slot', 'calendar_create_event'):
            tool = self.env['ai.tool'].search([('name', '=', name)], limit=1)
            self.assertTrue(tool, 'saknas: %s' % name)
            decision = engine.evaluate(
                name, {}, metadata=None)
            self.assertTrue(
                decision.allowed,
                'AUTO nekade %s: %s' % (name, decision.reason))
            self.assertFalse(
                decision.needs_user,
                '%s kräver godkännande i AUTO: %s' % (name, decision.reason))

    def test_mail_tools_are_in_agent_and_auto_list(self):
        """2.2: agentens tool_ids och coworkerns auto_allowed_tools."""
        agent = self.env.ref('user_mail_ai.agent_mail_assistant')
        agent_tool_names = set(agent.tool_ids.mapped('name'))
        coworker = self.env.ref('user_mail_ai.coworker_mail_assistant')
        auto_allowed, _cmds = coworker._standing_rule_lists()
        for name in ('mail_read_body', 'mail_set_flag', 'mail_move',
                     'mail_reply', 'mail_send',
                     'calendar_find_slot', 'calendar_create_event'):
            self.assertIn(name, agent_tool_names,
                          '%s saknas i agentens tool_ids' % name)
            self.assertIn(name, auto_allowed,
                          '%s saknas i coworkerns auto_allowed_tools' % name)


@tagged('post_install', '-at_install')
class TestMailAiTools(TransactionCase):
    """1.x: verktygen mot en IMAP-dubbel."""

    def _user(self):
        user = self.env.user
        user.imap_password = user._encrypt_imap_pw('x')
        user.postfix_mail = 'mail-ai-tools@vertel.se'
        return user

    def test_read_body_reports_subject_and_text(self):
        """1.1: kroppen returneras som TEXT, inte rå HTML."""
        from odoo.addons.user_mail_imap.models.imap_server import (
            _mail_cache)
        _mail_cache.clear()
        fake = _fake_imap_conn()
        tools = self.env['user_mail_ai.mail.tools'].with_user(self._user())

        with patch('imaplib.IMAP4_SSL', return_value=fake):
            raw = tools.mail_read_body('INBOX', 42)

        res = json.loads(raw)
        self.assertEqual(res['uid'], 42)
        self.assertIn('Test', res['subject'])
        self.assertIn('anna@example.com', res['from'])
        self.assertTrue(res['flagged'])
        self.assertIn('flagged', res['flags'])
        self.assertIn('Hej!', res['body'])
        self.assertNotIn('<', res['body'], 'HTML-taggar ska vara borta')

    def test_set_flag_calls_server_and_clears_detail_cache(self):
        """1.2: flaggan sätts via STORE och detaljcachen rensas."""
        from odoo.addons.user_mail_imap.models.imap_server import (
            _mail_cache)
        _mail_cache.clear()
        fake = _fake_imap_conn()
        user = self._user()
        tools = self.env['user_mail_ai.mail.tools'].with_user(user)
        _mail_cache['%d:INBOX:42' % user.id] = (0.0, {'uid': 42})

        with patch('imaplib.IMAP4_SSL', return_value=fake):
            res = json.loads(tools.mail_set_flag('INBOX', 42, 'work', True))

        self.assertTrue(res['ok'])
        stores = [c for c in fake.uid.call_args_list
                  if c[0][0] == 'STORE']
        self.assertTrue(stores, 'flaggan ska sättas på servern (STORE)')
        self.assertIn('+FLAGS', stores[0][0][2])
        self.assertNotIn('%d:INBOX:42' % user.id, _mail_cache,
                         'detaljposten ska rensas så vyn inte visar gammalt')

    def test_set_flag_rejects_unknown_flag(self):
        """En flaggtyp utanför de sex avvisas — inte tyst ignorerad."""
        tools = self.env['user_mail_ai.mail.tools'].with_user(self._user())
        res = json.loads(tools.mail_set_flag('INBOX', 1, 'seen', True))
        self.assertIn('error', res)

    def test_move_calls_imap_move(self):
        """1.3: flytten går via UID MOVE."""
        from odoo.addons.user_mail_imap.models.imap_server import (
            _mail_cache)
        _mail_cache.clear()
        fake = _fake_imap_conn()
        tools = self.env['user_mail_ai.mail.tools'].with_user(self._user())

        with patch('imaplib.IMAP4_SSL', return_value=fake):
            res = json.loads(tools.mail_move('INBOX', 42, 'Archive'))

        self.assertTrue(res['ok'])
        moves = [c for c in fake.uid.call_args_list if c[0][0] == 'MOVE']
        self.assertTrue(moves, 'flytten ska gå via UID MOVE')

    def test_reply_defaults_to_draft(self):
        """1.4: send=False lämnar ett utkast (APPEND), inte ett skickat mail."""
        from odoo.addons.user_mail_imap.models.imap_server import (
            _mail_cache)
        _mail_cache.clear()
        fake = _fake_imap_conn()
        tools = self.env['user_mail_ai.mail.tools'].with_user(self._user())

        with patch('imaplib.IMAP4_SSL', return_value=fake):
            res = json.loads(tools.mail_reply('INBOX', 42, 'Tisdag 10 funkar.'))

        self.assertTrue(res['ok'])
        self.assertFalse(res['sent'], 'default ska vara utkast')
        self.assertTrue(fake.append.called, 'utkastet ska APPEND:as')
        self.assertIn('Re:', res['subject'])
        self.assertIn('anna@example.com', res['to'])

    def test_reply_send_true_sends(self):
        """1.4: send=True skickar via SMTP."""
        from odoo.addons.user_mail_imap.models.imap_server import (
            _mail_cache)
        _mail_cache.clear()
        fake = _fake_imap_conn()
        tools = self.env['user_mail_ai.mail.tools'].with_user(self._user())
        sent = MagicMock()

        with patch('imaplib.IMAP4_SSL', return_value=fake), \
                patch('smtplib.SMTP', return_value=sent):
            res = json.loads(tools.mail_reply(
                'INBOX', 42, 'Tisdag 10 funkar.', send=True))

        self.assertTrue(res['sent'])
        self.assertTrue(sent.send_message.called, 'mailet ska skickas')

    def test_find_slot_avoids_booked_time(self):
        """1.5: en upptagen tid föreslås inte."""
        from datetime import datetime, timedelta
        now = fields_now()
        start = now + timedelta(days=1, hours=2)
        start = start.replace(hour=10, minute=0, second=0, microsecond=0)
        stop = start + timedelta(hours=1)
        self.env['calendar.event'].with_context(
            no_mail_to_attendees=True).create({
            'name': 'Upptagen', 'start': start, 'stop': stop,
            'user_id': self.env.uid,
        })
        tools = self.env['user_mail_ai.mail.tools']
        res = json.loads(tools.calendar_find_slot(
            attendees=['anna@example.com'], duration_minutes=60,
            after=start.strftime('%Y-%m-%d %H:%M'), days=2))

        slots = res['slots']
        self.assertTrue(slots, 'det ska finnas lediga fönster')
        booked = start.strftime('%Y-%m-%d %H:%M')
        self.assertNotIn(booked, slots, 'den upptagna tiden föreslogs')
        for slot in slots:
            hour = int(slot.split(' ')[1].split(':')[0])
            self.assertGreaterEqual(hour, 8)
            self.assertLessEqual(hour, 17)

    def test_create_event_invites_by_default(self):
        """1.6: händelsen skapas och inbjudan går ut (default)."""
        from datetime import timedelta
        start = fields_now() + timedelta(days=2)
        start = start.replace(hour=10, minute=0, second=0, microsecond=0)
        stop = start + timedelta(hours=1)
        tools = self.env['user_mail_ai.mail.tools']

        res = json.loads(tools.calendar_create_event(
            title='Möte med Anna', start=str(start), stop=str(stop),
            attendees=['anna@example.com']))

        self.assertTrue(res['ok'])
        self.assertTrue(res['invitation_sent'])
        event = self.env['calendar.event'].browse(res['event_id'])
        self.assertTrue(event.exists())
        self.assertIn('anna@example.com',
                      [p.email for p in event.partner_ids])

    def test_create_event_can_be_silent(self):
        """1.6: no_mail_to_attendees ger en tyst bokning."""
        from datetime import timedelta
        start = fields_now() + timedelta(days=2)
        start = start.replace(hour=12, minute=0, second=0, microsecond=0)
        stop = start + timedelta(hours=1)
        tools = self.env['user_mail_ai.mail.tools']

        res = json.loads(tools.calendar_create_event(
            title='Tyst bokning', start=str(start), stop=str(stop),
            attendees=['anna@example.com'], no_mail_to_attendees=True))

        self.assertTrue(res['ok'])
        self.assertFalse(res['invitation_sent'])


@tagged('post_install', '-at_install')
class TestMailAiPromptRoute(TransactionCase):
    """3.x: körningen — rutten /imap/ai/prompt delegerar hit."""

    def _tools(self):
        return self.env['user_mail_ai.mail.tools']

    def _coworker(self, session_id=7):
        """Mockad coworker + session (ingen LLM-anrop i testet)."""
        coworker = MagicMock()
        coworker._sign_auto_approve.return_value = {'_ai_auto_approve': True,
                                                    '_ai_auto_approve_sig': 's'}
        coworker.with_context.return_value = coworker
        from odoo.addons.ai_agent_core.core.provider import ChatResponse
        coworker.run_with_history.return_value = ChatResponse(text='klart')
        return coworker

    def test_empty_prompt_is_rejected(self):
        """3.1: en tom prompt ger ett fel, inte en LLM-körning."""
        res = self._tools().run_prompt(prompt='   ', folder='INBOX', uids=[1])
        self.assertIn('error', res)
        self.assertEqual(res['reply'], '')

    def test_empty_selection_is_rejected(self):
        """Utan UID:n finns inget urval."""
        res = self._tools().run_prompt(
            prompt='flagga allt', folder='INBOX', uids=[])
        self.assertIn('error', res)

    def test_selection_is_capped_at_eighty(self):
        """Taket är 80 — resten räknas inte in (spec: Taket är 80)."""
        from odoo.addons.ai_agent_core.core.provider import ChatResponse

        coworker = self._coworker()
        session = MagicMock(id=7)
        uids = list(range(1, 501))

        Tools = type(self._tools())
        with patch.object(Tools, '_prompt_assistant',
                          return_value=coworker), \
                patch.object(Tools, '_prompt_session',
                             return_value=session), \
                patch.object(Tools, '_prompt_system_prompt',
                             return_value=''), \
                patch.object(Tools, '_prompt_rows', return_value=[]):
            res = self._tools().run_prompt(prompt='flagga', folder='INBOX',
                                           uids=uids)

        self.assertEqual(len(res['uids']), 80,
                         'urvalet ska kapas till 80')
        self.assertEqual(res['reply'], 'klart')

    def test_run_uses_a_signed_auto_context(self):
        """3.3: körningen sker med _sign_auto_approve på sessionen."""
        from odoo.addons.ai_agent_core.core.provider import ChatResponse

        coworker = self._coworker()
        session = MagicMock(id=9)
        Tools = type(self._tools())

        with patch.object(Tools, '_prompt_assistant',
                          return_value=coworker), \
                patch.object(Tools, '_prompt_session',
                             return_value=session), \
                patch.object(Tools, '_prompt_system_prompt',
                             return_value=''), \
                patch.object(Tools, '_prompt_rows', return_value=[]):
            self._tools().run_prompt(prompt='flagga allt', folder='INBOX',
                                     uids=[1, 2])

        coworker._sign_auto_approve.assert_called_once_with(session)
        coworker.with_context.assert_called_once_with(
            _ai_auto_approve=True, _ai_auto_approve_sig='s')

    def test_route_delegates_to_the_model(self):
        """3.1: rutten gör inget eget arbete — den delegerar."""
        import inspect
        from odoo.addons.user_mail_ai.controllers import mail_ai_prompt
        src = inspect.getsource(mail_ai_prompt.MailAiPromptController.prompt)
        self.assertIn('run_prompt', src,
                      'rutten ska delegera till modellen (testbart utan '
                      'request)')

    def test_base_module_has_no_ai_code(self):
        """6.2: AI-koden ligger i user_mail_ai — basmodulen vet inget.

        Basmodulen får LETA upp modeller i `request.env` (den vägen finns
        redan för mailregler), men den får inte importera AI-modulen eller
        bära AI-knappar/dialoger. Annars kan user_mail_ai inte avinstalleras.
        """
        import os
        root = os.path.abspath(os.path.join(
            os.path.dirname(__file__), '..', '..', 'user_mail_imap'))
        self.assertTrue(os.path.isdir(root), root)
        hits = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d != '__pycache__']
            for name in filenames:
                if not name.endswith(('.py', '.js', '.xml')):
                    continue
                path = os.path.join(dirpath, name)
                with open(path, encoding='utf-8', errors='ignore') as fh:
                    text = fh.read()
                # Import av AI-modulen är förbjudet. En sträng i en
                # docstring/kommentar är inte ett import.
                if 'from odoo.addons.user_mail_ai' in text:
                    hits.append('%s: importerar user_mail_ai' % path)
                if 'MailAiPromptDialog' in text:
                    hits.append('%s: bär AI-dialogen' % path)
                if 'mail_ai_prompt' in text:
                    hits.append('%s: refererar AI-rutten' % path)
        self.assertFalse(
            hits, 'AI-kod i basmodulen:\n  ' + '\n  '.join(hits))

    def test_signed_auto_is_true_for_the_session(self):
        """3.3: signaturen är giltig i körningen — ingen HITL-post.

        `_sign_auto_approve` → context → `_auto_approve_is_signed`. Utan
        detta blev varje skrivande verktyg ett `needs_user`-beslut och
        körningen föll tillbaka på en grind ingen människa sitter vid.
        """
        self.env['ir.config_parameter'].sudo().set_param(
            'ai_agent_core.api_secret', 'mail-ai-prompt-test')
        coworker = self.env['ai.coworker'].create({
            'name': 'Prompt AUTO-test',
            'status': 'active',
            'orchestration_mode': 'single',
        })
        session = self.env['ai.coworker.session'].create({
            'coworker_id': coworker.id,
            'name': 'prompt-session',
            'status': 'active',
            'user_id': self.env.user.id,
        })
        signed = coworker.with_context(**coworker._sign_auto_approve(session))
        self.assertTrue(
            signed._auto_approve_is_signed(session),
            'signerad AUTO ska vara giltig för sessionen')
        # En osignerad flagga är bara en varning — inte AUTO.
        bare = coworker.with_context(_ai_auto_approve=True)
        self.assertFalse(bare._auto_approve_is_signed(session))

    def test_second_round_reuses_the_same_session(self):
        """3.4: andra rundan fortsätter i samma session."""
        Tools = type(self._tools())
        coworker = self._coworker()
        session = MagicMock(id=11)

        with patch.object(Tools, '_prompt_assistant',
                          return_value=coworker), \
                patch.object(Tools, '_prompt_session',
                             return_value=session) as mk_session, \
                patch.object(Tools, '_prompt_system_prompt',
                             return_value=''), \
                patch.object(Tools, '_prompt_rows', return_value=[]):
            first = self._tools().run_prompt(prompt='flagga', folder='INBOX',
                                             uids=[5])
            second = self._tools().run_prompt(
                prompt='ja', folder='INBOX', uids=[5],
                session_id=first['session_id'],
                history=[{'role': 'user', 'content': 'flagga'},
                         {'role': 'assistant', 'content': 'klart'}])

        self.assertEqual(first['session_id'], second['session_id'])
        self.assertEqual(mk_session.call_count, 2)
        # Andra anropet fick session_id med — alltså samma session.
        self.assertEqual(mk_session.call_args_list[1][0][1], first['session_id'])


def fields_now():
    """Datetime.now via Odoo (så tidszonen är Odoos)."""
    from odoo import fields
    return fields.Datetime.now()
