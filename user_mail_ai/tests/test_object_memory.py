# -*- coding: utf-8 -*-
"""Tester för okf-object-mail-index — företagsminne för objektsbunden mail.

Täcker de sex besluten i designen:
  D1  flaggan sätts selektivt (inte av mixinens create())
  D2  två urval: triage vs indexering
  D3  länken till affärsobjektet
  D4  AI-text blir aldrig koncept
  D5  attribution (assistenten skriver som sig själv)
  D6  brödtext ur mail.body, ingen .eml krävs
"""

from odoo.tests.common import TransactionCase


class TestMailMessageSelection(TransactionCase):
    """D2 — två oberoende urval över samma meddelande."""

    def setUp(self):
        super().setUp()
        self.MailMessage = self.env['mail.message']
        self.user = self.env.user
        self.task = self.env['project.task'].create({
            'name': 'Urvalstest', 'user_ids': [(6, 0, [self.user.id])]})
        self.customer = self.env['res.partner'].create({
            'name': 'Kund Urval', 'email': 'kund-urval@example.com'})

    def _msg(self, **kw):
        """Skapa ett mail med rimliga defaults; `suffix` gör id:t unikt."""
        suffix = kw.pop('suffix', '1')
        vals = {
            'model': 'project.task',
            'res_id': self.task.id,
            'message_id': '<urval-%s@example.com>' % suffix,
            'email_from': 'kund-urval@example.com',
            'author_id': self.customer.id,
            'subject': 'Fråga',
            'body': '<p>Hej, hjälp!</p>',
            'message_type': 'email',
        }
        vals.update(kw)
        return self.MailMessage.create(vals)

    # ── 2.1 _is_ingestable oförändrat ────────────────────────────────

    def test_ingestable_accepts_inbound_email(self):
        rec = self._msg(suffix='in')
        self.assertTrue(rec._is_ingestable())

    def test_ingestable_rejects_non_email_type(self):
        rec = self._msg(suffix='t1', message_type='comment')
        self.assertFalse(rec._is_ingestable())

    def test_ingestable_rejects_internal_subtype(self):
        note = self.env.ref('mail.mt_note')
        rec = self._msg(suffix='t2', subtype_id=note.id)
        self.assertFalse(rec._is_ingestable())

    def test_ingestable_rejects_without_object(self):
        rec = self._msg(suffix='t3', model=False, res_id=False)
        self.assertFalse(rec._is_ingestable())

    def test_ingestable_rejects_internal_author(self):
        """Avsändaren är en inloggad användare → vårt eget svar.

        Mätt 2026-11-11: `self.env.user.partner_id` har ingen AKTIV
        `res.users`-rad i testdatabasen, så testet prövade ingenting. Vi
        skapar en riktig användare — det är vad produktionsfallet ser.
        """
        colleague = self.env['res.users'].create({
            'name': 'Kollegen',
            'login': 'kollegen-urval@example.com',
            'email': 'kollegen-urval@example.com',
            'groups_id': [(6, 0, [self.env.ref('base.group_user').id])],
            'company_id': self.env.company.id,
            'company_ids': [(6, 0, [self.env.company.id])],
        })
        rec = self._msg(
            suffix='t4', author_id=colleague.partner_id.id)
        self.assertTrue(
            self.env['res.users'].search(
                [('partner_id', '=', rec.author_id.id)], limit=1),
            'testet kräver att avsändaren är en riktig användare')
        self.assertFalse(rec._is_ingestable())

    # ── 2.2 _is_indexable, vidare ────────────────────────────────────

    def test_indexable_accepts_inbound_email(self):
        rec = self._msg(suffix='i1')
        self.assertTrue(rec._is_indexable())

    def test_indexable_accepts_internal_comment(self):
        """Vårt eget svar: inte ett ärende, men väl kunskap."""
        rec = self._msg(
            suffix='i2', message_type='comment',
            author_id=self.user.partner_id.id,
            email_from=self.user.email or 'intern@example.com')
        self.assertFalse(rec._is_ingestable())
        self.assertTrue(rec._is_indexable())

    def test_indexable_rejects_tracking_notification(self):
        rec = self._msg(suffix='i3', message_type='notification')
        self.assertFalse(rec._is_indexable())

    def test_indexable_rejects_auto_comment(self):
        rec = self._msg(suffix='i4', message_type='auto_comment')
        self.assertFalse(rec._is_indexable())

    def test_indexable_rejects_user_notification(self):
        """Typen kan inte skapas via `create()` (Odoo core kräver en
        notifieringsväg), så vi prövar predikatet på ett befintligt record
        med fältet satt — samma sak som nätet ser vid indexering."""
        rec = self._msg(suffix='i5')
        rec.write({'message_type': 'comment'})
        self.assertTrue(rec._is_indexable())
        # Predikatet är en ren fältläsning: sätt fältet i minnet och pröva.
        rec.message_type = 'user_notification'
        self.assertFalse(rec._is_indexable())
        rec.message_type = 'comment'

    def test_indexable_rejects_email_outgoing(self):
        rec = self._msg(suffix='i6', message_type='email_outgoing')
        self.assertFalse(rec._is_indexable())

    def test_indexable_rejects_internal_subtype(self):
        note = self.env.ref('mail.mt_note')
        rec = self._msg(suffix='i7', subtype_id=note.id)
        self.assertFalse(rec._is_indexable())

    def test_indexable_rejects_without_object(self):
        rec = self._msg(suffix='i8', model=False, res_id=False)
        self.assertFalse(rec._is_indexable())

    def test_indexable_rejects_technical_model(self):
        """Chatter på systemets eget liv är inte affärskorrespondens.

        Mätt 2026-11-11: ett påhittat `res_id` kastar i Odoo cores
        `_get_reply_to` (`KeyError`), så raden skapas aldrig och testet
        prövade e-posthantering i stället för urvalet. Vi skapar en riktig
        session — det är den modell som dominerar chatter-volymen i drift.
        """
        coworker = self.env.ref(
            'user_mail_ai.coworker_mail_assistant', raise_if_not_found=False)
        session = self.env['ai.coworker.session'].create({
            'coworker_id': coworker.id if coworker else False,
            'status': 'active',
            'user_id': self.user.id,
        })
        rec = self._msg(
            suffix='i9', model='ai.coworker.session', res_id=session.id)
        self.assertFalse(rec._is_indexable())

    def test_indexable_rejects_no_ingest_context(self):
        """Markören ska gälla även när predikatet prövas direkt."""
        rec = self._msg(suffix='i10')
        self.assertTrue(rec._is_indexable())
        self.assertFalse(
            rec.with_context(user_mail_ai_no_ingest=True)._is_indexable())

    # ── 2.3 affärsobjektlistan som data ──────────────────────────────

    def test_business_models_readable_as_data(self):
        models = self.MailMessage._okf_business_models()
        self.assertIn('crm.lead', models)
        self.assertIn('helpdesk.ticket', models)
        self.assertNotIn('ai.coworker.session', models)

    def test_business_models_registration_overrides(self):
        self.MailMessage._okf_register_business_models(['crm.lead'])
        self.assertEqual(self.MailMessage._okf_business_models(), {'crm.lead'})
        # Återställ så efterföljande tester ser defaultlistan
        from odoo.addons.user_mail_ai.models.mail_message import (
            _DEFAULT_BUSINESS_MODELS)
        self.MailMessage._okf_register_business_models(
            _DEFAULT_BUSINESS_MODELS)

    def test_model_outside_list_is_rejected(self):
        self.MailMessage._okf_register_business_models(['crm.lead'])
        try:
            rec = self._msg(suffix='i11')  # projektuppgift, ej i listan
            self.assertFalse(rec._is_indexable())
        finally:
            from odoo.addons.user_mail_ai.models.mail_message import (
                _DEFAULT_BUSINESS_MODELS)
            self.MailMessage._okf_register_business_models(
                _DEFAULT_BUSINESS_MODELS)


class TestMailMessageQueue(TransactionCase):
    """D1 — flaggan sätts selektivt; kön fylls bara av korrespondens."""

    def setUp(self):
        super().setUp()
        self.MailMessage = self.env['mail.message']
        self.user = self.env.user
        self.task = self.env['project.task'].create({
            'name': 'Kötest', 'user_ids': [(6, 0, [self.user.id])]})
        self.customer = self.env['res.partner'].create({
            'name': 'Kund Kö', 'email': 'kund-ko@example.com'})

    def test_tracking_note_is_not_queued(self):
        """3.1 — en notis ska aldrig hamna i kön."""
        rec = self.MailMessage.create({
            'model': 'project.task', 'res_id': self.task.id,
            'message_id': '<ko-note@example.com>',
            'message_type': 'notification',
            'subtype_id': self.env.ref('mail.mt_note').id,
            'body': '<p>Note added</p>',
        })
        self.assertFalse(rec.okf_dirty,
                         'Tracking-notis får inte köas för indexering')

    def test_accepted_mail_is_queued(self):
        """3.4 — korrespondens ska köas."""
        rec = self.MailMessage.create({
            'model': 'project.task', 'res_id': self.task.id,
            'message_id': '<ko-mail@example.com>',
            'email_from': 'kund-ko@example.com',
            'author_id': self.customer.id,
            'subject': 'Fråga', 'body': '<p>Hej</p>',
            'message_type': 'email',
        })
        self.assertTrue(rec.okf_dirty,
                        'Affärskorrespondens ska köas för indexering')

    def test_dirty_fields_still_empty(self):
        """3.3 — write() på body får inte tända flaggan."""
        rec = self.MailMessage.create({
            'model': 'project.task', 'res_id': self.task.id,
            'message_id': '<ko-write@example.com>',
            'email_from': 'kund-ko@example.com',
            'author_id': self.customer.id,
            'subject': 'Fråga', 'body': '<p>Hej</p>',
            'message_type': 'email',
        })
        self.env.cr.execute(
            'UPDATE mail_message SET okf_dirty = false WHERE id = %s',
            (rec.id,))
        rec.invalidate_recordset(['okf_dirty'])
        rec.write({'body': '<p>Ändrad</p>'})
        self.assertFalse(rec.okf_dirty,
                         'write() ska inte återindexera ett immutabelt mail')

    def test_registered_for_indexing(self):
        """3.2 — vår `_register_hook()` registrerar modellen.

        Mätt 2026-11-11: det räckte inte att asserta på den globala listan
        — den muteras in-place av en annan bryggas test, så resultatet
        berodde på testordningen. Vi tömmer listan, kör vår hook och ser
        att den fyller på den. Då prövas HOOKEN, inte ordningen.
        """
        from odoo.addons.ai_agent_core.models.ai_okf_mixin import (
            _OKF_EXTRA_INDEXABLE)
        self.addCleanup(lambda: _OKF_EXTRA_INDEXABLE.__setitem__(
            slice(None), saved))
        saved = list(_OKF_EXTRA_INDEXABLE)
        _OKF_EXTRA_INDEXABLE[:] = []
        self.MailMessage._register_hook()
        self.assertIn('mail.message',
                      self.env['ai.okf.mixin']._okf_indexable_models())


class TestMailMessageSkipNet(TransactionCase):
    """D2 — brusnätet avför på samma grunder som predikatet."""

    def setUp(self):
        super().setUp()
        self.MailMessage = self.env['mail.message']
        self.task = self.env['project.task'].create({
            'name': 'Nättest', 'user_ids': [(6, 0, [self.env.user.id])]})

    def test_net_rejects_notification(self):
        rec = self.MailMessage.create({
            'model': 'project.task', 'res_id': self.task.id,
            'message_id': '<nat-notif@example.com>',
            'message_type': 'notification',
            'body': '<p>Note</p>',
        })
        self.assertTrue(rec._okf_skip_reason())

    def test_net_rejects_without_object(self):
        rec = self.MailMessage.create({
            'message_id': '<nat-obj@example.com>',
            'message_type': 'email',
            'body': '<p>Hej</p>',
        })
        self.assertTrue(rec._okf_skip_reason())

    def test_net_accepts_business_mail(self):
        partner = self.env['res.partner'].create({
            'name': 'Kund Nät', 'email': 'kund-nat@example.com'})
        rec = self.MailMessage.create({
            'model': 'project.task', 'res_id': self.task.id,
            'message_id': '<nat-ok@example.com>',
            'email_from': 'kund-nat@example.com',
            'author_id': partner.id,
            'subject': 'Fråga', 'body': '<p>Hej</p>',
            'message_type': 'email',
        })
        self.assertIsNone(rec._okf_skip_reason())

    def test_net_rejects_empty_body_and_subject(self):
        partner = self.env['res.partner'].create({
            'name': 'Kund Tom', 'email': 'kund-tom@example.com'})
        rec = self.MailMessage.create({
            'model': 'project.task', 'res_id': self.task.id,
            'message_id': '<nat-tom@example.com>',
            'email_from': 'kund-tom@example.com',
            'author_id': partner.id,
            'message_type': 'email',
        })
        self.assertEqual(rec._okf_skip_reason(), 'tomt mail')


class TestMailMessageLinks(TransactionCase):
    """D3 — konceptet bär länken till affärsobjektet."""

    def setUp(self):
        super().setUp()
        self.MailMessage = self.env['mail.message']
        self.task = self.env['project.task'].create({
            'name': 'Länktest', 'user_ids': [(6, 0, [self.env.user.id])]})
        self.partner = self.env['res.partner'].create({
            'name': 'Kund Länk', 'email': 'kund-lank@example.com'})

    def test_links_extra_returns_object_ref(self):
        rec = self.MailMessage.create({
            'model': 'project.task', 'res_id': self.task.id,
            'message_id': '<lank-1@example.com>',
            'email_from': 'kund-lank@example.com',
            'author_id': self.partner.id,
            'subject': 'Fråga', 'body': '<p>Hej</p>',
            'message_type': 'email',
        })
        links = rec._okf_links_extra()
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]['ref'], 'project.task,%s' % self.task.id)
        self.assertEqual(links[0]['basis'], 'explicit')

    def test_links_extra_empty_without_object(self):
        rec = self.MailMessage.create({
            'message_id': '<lank-2@example.com>',
            'message_type': 'email', 'body': '<p>Hej</p>',
        })
        self.assertEqual(rec._okf_links_extra(), [])


class TestAssistantAttribution(TransactionCase):
    """D5 — AI-text tillskrivs assistenten, aldrig en människa."""

    def setUp(self):
        super().setUp()
        self.MailMessage = self.env['mail.message']
        self.coworker = self.env.ref(
            'user_mail_ai.coworker_mail_assistant', raise_if_not_found=False)
        if not self.coworker:
            self.coworker = self.env['ai.coworker'].create({
                'name': 'Mail-hjälpredan', 'status': 'active',
                'orchestration_mode': 'single'})
        self.task = self.env['project.task'].create({
            'name': 'Attributionstest',
            'user_ids': [(6, 0, [self.env.user.id])]})

    def test_assistant_is_detected_by_partner(self):
        """Assistentens partner ska identifieras som AI, inte som människa.

        Mätt 2026-11-11: `_ensure_partner()` återanvänder en partner som
        redan finns på coworkern — och i den här databasen är den kopplad
        till en `res.users` (bot-användaren). Det gör att ett test på
        "partnern får inte ha en användare" prövar fel sak.

        Det som spelar roll är att `_is_assistant_authored()` svarar True
        för assistentens meddelanden — oavsett om partnern råkar ha en
        användarrad.
        """
        partner = self.coworker._ensure_partner()
        self.assertTrue(partner)
        rec = self.MailMessage.create({
            'model': 'project.task', 'res_id': self.task.id,
            'message_id': '<att-0@example.com>',
            'author_id': partner.id,
            'body': '<p>AI-svar</p>',
            'message_type': 'comment',
        })
        self.assertTrue(rec._is_assistant_authored())

    def test_assistant_authored_message_is_rejected(self):
        """6.4 — assistentens text får aldrig bli koncept."""
        partner = self.coworker._ensure_partner()
        rec = self.MailMessage.create({
            'model': 'project.task', 'res_id': self.task.id,
            'message_id': '<att-1@example.com>',
            'author_id': partner.id,
            'body': '<p>Det beror på API-nyckeln.</p>',
            'message_type': 'comment',
        })
        self.assertTrue(rec._is_assistant_authored())
        self.assertFalse(rec._is_indexable())

    def test_human_author_is_not_flagged_as_assistant(self):
        rec = self.MailMessage.create({
            'model': 'project.task', 'res_id': self.task.id,
            'message_id': '<att-2@example.com>',
            'author_id': self.env.user.partner_id.id,
            'body': '<p>Vårt svar</p>',
            'message_type': 'comment',
        })
        self.assertFalse(rec._is_assistant_authored())


class TestMailBodySource(TransactionCase):
    """D6 — brödtexten läses ur mail.body, ingen .eml krävs."""

    def setUp(self):
        super().setUp()
        self.MailMessage = self.env['mail.message']
        self.task = self.env['project.task'].create({
            'name': 'Bodytest', 'user_ids': [(6, 0, [self.env.user.id])]})
        self.partner = self.env['res.partner'].create({
            'name': 'Kund Body', 'email': 'kund-body@example.com'})

    def test_body_source_reads_body_without_eml(self):
        rec = self.MailMessage.create({
            'model': 'project.task', 'res_id': self.task.id,
            'message_id': '<body-1@example.com>',
            'email_from': 'kund-body@example.com',
            'author_id': self.partner.id,
            'subject': 'Leverans i maj',
            'body': '<p>Vi lovade leverans i maj.</p>',
            'message_type': 'email',
        })
        body = rec._okf_body_source()
        self.assertIn('Leverans i maj', body)
        self.assertIn('leverans i maj', body.lower())
        self.assertIn('project.task,%s' % self.task.id, body)

    def test_summary_is_deterministic(self):
        """7.2 — sammanfattningen är gratis och stabil, ingen LLM."""
        rec = self.MailMessage.create({
            'model': 'project.task', 'res_id': self.task.id,
            'message_id': '<body-2@example.com>',
            'email_from': 'kund-body@example.com',
            'author_id': self.partner.id,
            'subject': 'Faktura 123',
            'body': '<p>Se bifogad faktura.</p>',
            'message_type': 'email',
        })
        first = rec._okf_summary_source()
        second = rec._okf_summary_source()
        self.assertEqual(first, second)
        self.assertIn('Faktura 123', first)


class TestMachineSender(TransactionCase):
    """Maskinavsändare blir aldrig företagsminne.

    MÄTT I DRIFT 2026-11-12: de två FÖRSTA koncepten som den nya
    indexeringen producerade var cron-rapporter från `root@vertel.se`.
    Filtret fångade dem inte — de är `message_type='email'`, har icke-intern
    subtype och sitter på ett `crm.lead`. Alla tre villkoren var sanna.
    """

    def setUp(self):
        super().setUp()
        self.MailMessage = self.env['mail.message']
        self.task = self.env['project.task'].create({
            'name': 'Maskintest', 'user_ids': [(6, 0, [self.env.user.id])]})

    def _msg(self, email_from, suffix):
        return self.MailMessage.create({
            'model': 'project.task', 'res_id': self.task.id,
            'message_id': '<maskin-%s@example.com>' % suffix,
            'email_from': email_from,
            'subject': 'Rapport',
            'body': '<p>Innehåll</p>',
            'message_type': 'email',
        })

    def test_cron_report_is_not_indexable(self):
        rec = self._msg('root@vertel.se', 'cron')
        self.assertFalse(rec._is_indexable())
        self.assertFalse(rec.okf_dirty, 'cron-rapport får inte köas')

    def test_cron_author_name_is_detected(self):
        rec = self._msg(
            '"Cron <root@ocean1> run-parts" <root@vertel.se>', 'cron2')
        self.assertFalse(rec._is_indexable())

    def test_dmarc_aggregate_is_not_indexable(self):
        rec = self._msg('dmarcreport@microsoft.com', 'dmarc')
        self.assertFalse(rec._is_indexable())

    def test_business_noreply_is_still_indexable(self):
        """`noreply@e-avrop.com` är en upphandlingstjänst, inte en maskin.

        Mätt: 26 opportunities i drift. Att avvisa den på namnet hade
        tystat en riktig kund.
        """
        rec = self._msg('"e-Avrop" <noreply@e-avrop.com>', 'avrop')
        self.assertTrue(rec._is_indexable())
        self.assertTrue(rec.okf_dirty)

    def test_notifications_from_customer_is_indexable(self):
        rec = self._msg(
            '"Peter Falk" <notifications@cavarosawine.se>', 'notif')
        self.assertTrue(rec._is_indexable())

    def test_net_rejects_machine_sender(self):
        rec = self._msg('root@vertel.se', 'net')
        self.assertEqual(rec._okf_skip_reason(),
                         'maskinavsändare root@vertel.se')

