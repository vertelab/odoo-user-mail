# -*- coding: utf-8 -*-
"""Tester för user_mail_ai — triage, ingestion, partner, Teams→calendar."""

import base64
from datetime import datetime, timedelta

from odoo.tests.common import TransactionCase


def make_raw_email(message_id='<ai-test-1@example.com>', subject='Test',
                   frm='Anna <anna@example.com>', to='kalle@vertel.se',
                   body='Hej Kalle!\nHär är ett testmail.', with_ics=False):
    from email.message import EmailMessage
    msg = EmailMessage()
    msg['Message-ID'] = message_id
    msg['Subject'] = subject
    msg['From'] = frm
    msg['To'] = to
    msg['Date'] = 'Mon, 05 Aug 2026 10:00:00 +0200'
    msg.set_content(body)
    if with_ics:
        ics = (
            'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//Test//EN\r\n'
            'BEGIN:VEVENT\r\nUID:test-uid-1@example.com\r\n'
            'SUMMARY:Teams-möte med Anna\r\n'
            'DTSTART:20260810T140000Z\r\nDTEND:20260810T150000Z\r\n'
            'ORGANIZER:mailto:anna@example.com\r\n'
            'DESCRIPTION:https://teams.microsoft.com/l/meetup-join/abc\r\n'
            'END:VEVENT\r\nEND:VCALENDAR\r\n'
        )
        # `add_attachment` med `str` + `maintype` går till
        # set_text_content(), som inte tar maintype (Python 3.12).
        # Råbytes tar den generiska grenen och ger samma MIME-typ.
        #
        # TEKENUPP-SÄTTNINGEN MÅSTE ANGES: en text/calendar-del utan
        # `charset` läses som ASCII, och `part.get_content()` gör då
        # `Teams-möte` till `Teams-m\ufffd\ufffdte` — testet såg rätt ut
        # men jämförde en trasig sträng.
        msg.add_attachment(ics.encode('utf-8'), filename='invite.ics',
                           maintype='text', subtype='calendar',
                           params={'charset': 'utf-8'})
    return msg.as_bytes()


class TestUserMailAi(TransactionCase):

    def setUp(self):
        super().setUp()
        self.Mail = self.env['user_mail_ai.mail']
        self.imap = self.env['user.mail.imap']
        self.user = self.env.user
        self.imap_model = self.env['user.mail.imap']

    def _ingest_raw(self, raw, user=None):
        """Normalisera + ingesta, med råbytesen skickade som parameter.

        Pollern skickar dem via `raw_sink` (se `_on_new_message_raw`); här
        går de direkt till `_ingest_message`, vilket är samma kontrakt.
        """
        norm = self.imap_model._normalize_message(raw, folder='INBOX')
        return self.Mail._ingest_message(
            norm, user=user or self.user, raw_bytes=raw)

    # ── Modell & livscykel ──────────────────────────────────────────

    def test_model_exists(self):
        # RÄTTAT 2026-11-11: `assertTrue(self.Mail)` prövar ett EMPTY
        # recordset — det är alltid falsy i Odoo, så testet kunde aldrig
        # passera. Vi prövar att modellen är laddad och bär fälten.
        self.assertIn('user_mail_ai.mail', self.env)
        self.assertIn('reply_suggested', self.Mail._fields)
        self.assertIn('object_link_candidate', self.Mail._fields)

    def test_ingest_creates_triage(self):
        rec = self._ingest_raw(make_raw_email())
        self.assertTrue(rec)
        self.assertEqual(rec.status, 'new')
        self.assertEqual(rec.subject, 'Test')
        self.assertEqual(rec.user_id, self.user)
        self.assertEqual(rec.message_id, '<ai-test-1@example.com>')
        self.assertEqual(rec.folder, 'INBOX')

    def test_ingest_dedup(self):
        raw = make_raw_email()
        r1 = self._ingest_raw(raw)
        r2 = self._ingest_raw(raw)
        self.assertEqual(r1.id, r2.id)

    def test_lifecycle(self):
        # Fixturen är daterad 2026-08-05. Åldersgrinden
        # (`user_mail_ai.dispatch_max_age_days`, default 14) ser den som
        # för gammal att ÅTGÄRDA och skickar den rakt till 'processed' —
        # då kan omklassificeringen aldrig landa i 'new'. Grinden prövas
        # i sitt eget test; här stänger vi av den så livscykeln prövas.
        self.env['ir.config_parameter'].sudo().set_param(
            'user_mail_ai.dispatch_max_age_days', 'none')
        rec = self._ingest_raw(make_raw_email())
        rec.action_mark_processed()
        self.assertEqual(rec.status, 'processed')
        rec.action_reclassify()
        self.assertEqual(rec.status, 'new')

    # ── Partner-resolution ──────────────────────────────────────────

    def test_partner_resolved_or_created(self):
        rec = self._ingest_raw(make_raw_email(
            frm='Anna <anna@example.com>'))
        self.assertTrue(rec.partner_id)
        self.assertEqual(rec.partner_id.email, 'anna@example.com')

    def test_partner_reused_for_known_email(self):
        raw = make_raw_email()
        rec = self._ingest_raw(raw)
        partner = rec.partner_id
        rec2 = self._ingest_raw(make_raw_email(
            message_id='<ai-test-2@example.com>'))
        self.assertEqual(rec2.partner_id.id, partner.id)

    # ── OKF-arkiv + eml ─────────────────────────────────────────────

    def test_raw_eml_attachment_stored(self):
        rec = self._ingest_raw(make_raw_email())
        att = self.env['ir.attachment'].search([
            ('res_model', '=', 'user_mail_ai.mail'),
            ('res_id', '=', rec.id)], limit=1)
        self.assertTrue(att)
        self.assertEqual(att.mimetype, 'message/rfc822')
        self.assertIn(b'<ai-test-1@example.com>',
                      base64.b64decode(att.datas))

    def test_okf_archive_created(self):
        """Ingest flaggar posten — indexeraren sköter arkiveringen.

        Konceptet skapas INTE synkront i `_ingest_message` (mail-okf-
        indexing D1: inget AI-arbete i create-vägen). Det som ska vara
        sant direkt efter ingest är att posten står i kön.
        """
        if 'ai.okf.concept' not in self.env:
            return
        rec = self._ingest_raw(make_raw_email())
        rec.invalidate_recordset(['okf_dirty'])
        self.assertTrue(rec.okf_dirty,
                        "posten ska vara flaggad för OKF-indexering")

    # ── Teams-detektering ───────────────────────────────────────────

    def test_detect_teams_via_ics_attachment(self):
        rec = self._ingest_raw(make_raw_email(with_ics=True))
        self.assertTrue(rec._detect_teams_invite())

    def test_detect_teams_via_subject(self):
        rec = self._ingest_raw(make_raw_email(
            subject='Inbjudan till Teams-möte'))
        self.assertTrue(rec._detect_teams_invite())

    def test_no_teams_for_normal_mail(self):
        rec = self._ingest_raw(make_raw_email())
        self.assertFalse(rec._detect_teams_invite())

    # ── Teams-inbjudan → calendar.event ─────────────────────────────

    def test_teams_handler_creates_event(self):
        rec = self._ingest_raw(make_raw_email(with_ics=True))
        # Handlern vaktar på `teams_invite`, som sätts av `_classify()`.
        # I pipelinen är flaggan alltid satt när handlern körs; här anropas
        # handlern direkt och vi sätter den som klassificeraren skulle.
        rec.write({'teams_invite': True})
        rec._handle_teams_invite()
        self.assertTrue(rec.calendar_event_id)
        event = rec.calendar_event_id
        self.assertEqual(event.name, 'Teams-möte med Anna')
        self.assertIn('teams.microsoft.com', event.description or '')
        self.assertEqual(event.start,
                         datetime(2026, 8, 10, 14, 0, 0))
        self.assertEqual(event.stop, datetime(2026, 8, 10, 15, 0, 0))
        self.assertEqual(rec.status, 'processed')

    def test_teams_handler_no_duplicate(self):
        rec = self._ingest_raw(make_raw_email(with_ics=True))
        rec.write({'teams_invite': True})
        event1 = rec._handle_teams_invite()
        event2 = rec._handle_teams_invite()
        self.assertEqual(event1.id, event2.id)
        count = self.env['calendar.event'].search_count([
            ('name', '=', 'Teams-möte med Anna')])
        self.assertEqual(count, 1)

    # ── Klassificering (deterministisk del, ingen LLM i test) ───────

    def test_classify_teams_without_provider(self):
        rec = self._ingest_raw(make_raw_email(with_ics=True))
        rec._classify()
        self.assertTrue(rec.teams_invite)
        self.assertEqual(rec.status, 'classified')

    def test_classify_without_provider_graceful(self):
        rec = self._ingest_raw(make_raw_email())
        rec._classify()
        # Utan default-modell ska det inte krascha — antingen klassat eller
        # kvar i new med notis.
        self.assertIn(rec.status, ('new', 'classified'))

    # ── Hjälpredan (seed) ───────────────────────────────────────────

    def test_coworker_seeded(self):
        coworker = self.env.ref(
            'user_mail_ai.coworker_mail_assistant', raise_if_not_found=False)
        self.assertTrue(coworker)
        self.assertEqual(coworker.name, 'Mail-hjälpredan')
        self.assertTrue(coworker.agent_ids)
        self.assertTrue(coworker.heartbeat_enabled)

    def test_graph_node_definition(self):
        definition = self.env['graph.node.definition'].search([
            ('graph_label', '=', 'MailMessage')], limit=1)
        self.assertTrue(definition)
        self.assertEqual(definition.model_id.model, 'user_mail_ai.mail')

    # ── Integritet (ACL/record-rule) ────────────────────────────────

    def test_privacy_rule_exists(self):
        rule = self.env['ir.rule'].search([
            ('model_id.model', '=', 'user_mail_ai.mail')], limit=1)
        self.assertTrue(rule)
        self.assertIn('user_id', rule.domain_force or '')

    # ── INC-2026-10-19: råbytes bärs inte genom pipelinen ───────────

    def test_ingest_without_raw_bytes_still_works(self):
        """Ingest ska fungera utan råbytes — de är inte ett krav."""
        raw = make_raw_email(message_id='<no-raw@example.com>')
        norm = self.imap_model._normalize_message(raw, folder='INBOX')
        self.assertNotIn('raw', norm)
        rec = self.Mail._ingest_message(norm, user=self.user)
        self.assertTrue(rec)
        self.assertEqual(rec.message_id, '<no-raw@example.com>')

    def test_normalized_mail_carries_no_raw_bytes(self):
        """Den normaliserade formen får inte bära meddelandets råbytes."""
        raw = make_raw_email()
        norm = self.imap_model._normalize_message(raw, folder='INBOX')
        self.assertNotIn('raw', norm)
        self.assertIn('thread_refs', norm)

    def test_stashed_raw_is_consumed_by_ingest(self):
        """Pollerns raw_sink-kö konsumeras av ingest och lämnas tom."""
        raw = make_raw_email(message_id='<stash@example.com>')
        norm = self.imap_model._normalize_message(raw, folder='INBOX')
        self.Mail._stash_raw('<stash@example.com>', raw)
        rec = self.Mail._ingest_message(norm, user=self.user)
        att = self.env['ir.attachment'].search([
            ('res_model', '=', 'user_mail_ai.mail'),
            ('res_id', '=', rec.id)], limit=1)
        self.assertTrue(att, '.eml ska skapas från den stashade råbytesen')
        self.assertEqual(self.Mail._RAW_STASH, {},
                         'kön ska vara tom efter konsumtion')

    def test_raw_stash_cleared_after_batch(self):
        """Kön får inte växa — den töms när batchen är slut."""
        self.Mail._stash_raw('<leftover@example.com>', b'x' * 1024)
        self.imap._on_new_messages([])
        self.assertEqual(self.Mail._RAW_STASH, {})
