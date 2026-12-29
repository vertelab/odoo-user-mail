# -*- coding: utf-8 -*-
"""user_mail_ai.mail — tunn triage-modell för mail-hjälpredan.

Livscykel: new → classified → processed | ignored.
- Ingest: _ingest_message() (IMAP-poller nu, mailgateway i Skiva 2).
- OKF-arkiv: ingest sätter bara `okf_dirty`; `cron_okf_index_dirty`
  arkiverar via `ai.okf.mixin` (se models/user_mail_ai_okf.py).
- Graf: :MailMessage + SENT_BY registreras via data/graph_mail_node.xml.
- Klassificering: zero-shot (ProviderFactory) + deterministisk Teams-detektering.
- Teams-inbjudan → calendar.event (autonomt, låg risk) + notis.
"""

import asyncio
import base64
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime

import icalendar

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

# `Message`/`Role` krävs: provider.chat() tar dataclass-objekt, inte dicts
# (den anropade `msg.to_openai()` och föll med
# "'dict' object has no attribute 'to_openai'").
try:
    from odoo.addons.ai_agent_core.core.provider import (
        Message, ProviderFactory, Role,
    )
except ImportError:  # pragma: no cover
    Message = ProviderFactory = Role = None

_TEAMS_KEYWORDS = (
    'invitation', 'inbjudan', 'mötesinbjudan', 'motesinbjudan',
    'meeting invitation', 'teams', 'join meeting',
)

# Free mail providers — never create a "company" partner for these domains.
_FREE_MAIL_DOMAINS = frozenset((
    'gmail.com', 'googlemail.com', 'outlook.com', 'hotmail.com',
    'live.com', 'live.se', 'msn.com', 'yahoo.com', 'yahoo.se',
    'icloud.com', 'me.com', 'mac.com', 'aol.com', 'gmx.com', 'gmx.net',
    'proton.me', 'protonmail.com', 'telia.com', 'bredband.net',
    'comhem.se', 'spray.se', 'swipnet.se',
))


class UserMailAiMail(models.Model):
    _name = 'user_mail_ai.mail'
    _description = 'Mail-hjälpredan: triage'
    _inherit = ['mail.thread', 'ai.okf.mixin']
    _order = 'received_at desc, id desc'

    # OKF-taggar: egen relationstabell (en many2many kan inte ligga på en
    # abstrakt mixin — den ger samma tabell för alla ärvande modeller).
    okf_tags = fields.Many2many(
        'ai.okf.tag', 'user_mail_ai_mail_okf_tag_rel', 'res_id', 'tag_id',
        string='OKF Tags')

    # ── Identitet / källa ────────────────────────────────────────────
    user_id = fields.Many2one(
        'res.users', string='Ägare', required=True, ondelete='cascade',
        index=True, default=lambda self: self.env.user)
    message_id = fields.Char(
        string='Message-ID', required=True, index=True,
        help='Universell dedup-nyckel (IMAP + mailgateway).')
    raw_message_id = fields.Many2one(
        'mail.message', string='Källmeddelande', ondelete='set null',
        help='Sätts vid mailgateway-ingestion (Skiva 2).')
    object_model = fields.Char(
        'Objektmodell', index=True,
        help='Odoo-modell för källobjektet (mailgateway/promotion).')
    object_res_id = fields.Integer(
        'Objekt-id',
        help='Record-id för källobjektet (mailgateway/promotion).')
    source_uid = fields.Integer(
        'IMAP-UID', index=True,
        help='UID i källmappen — behövs för mapp-flytt/flaggor.')
    source_folder = fields.Char('Källmapp', default='INBOX')

    # ── Skiva 2: promotion / utkast / handoff / reply-zero ──
    promotion_hitl_id = fields.Many2one(
        'ai.coworker.hitl', string='Promotion-HITL', ondelete='set null')
    draft_folder = fields.Char('Utkastmapp')
    draft_uid = fields.Integer('Utkast-UID')
    reply_draft = fields.Text('Svarsutkast')
    send_hitl_id = fields.Many2one(
        'ai.coworker.hitl', string='Skick-HITL', ondelete='set null')
    handoff_coworker_id = fields.Many2one(
        'ai.coworker', string='Specialist (handoff)', ondelete='set null')
    handoff_state = fields.Selection([
        ('none', 'Ingen'),
        ('handed_off', 'Delegerad'),
        ('done', 'Klar'),
        ('failed', 'Misslyckad'),
    ], string='Handoff', default='none')
    reply_needed = fields.Boolean('Kräver svar', default=True)
    awaiting_reply = fields.Boolean('Väntar på svar', default=False)
    matched_rules = fields.Text('Matchade LLM-regler (JSON)', default='[]')
    interest_components = fields.Text('Intresse-komponenter (JSON)')
    follow_up_at = fields.Datetime('Följ upp', index=True,
                                   help='Heartbeat: förfallen uppföljning → nudge.')
    subject = fields.Char('Ämne')
    from_email = fields.Char('Avsändare (email)')
    from_name = fields.Char('Avsändare (namn)')
    received_at = fields.Datetime('Mottagen')
    folder = fields.Char('Mapp', default='INBOX')
    attachments_info = fields.Text(
        'Bilagor (JSON)', default='[]',
        help='Lista av {filename, content_type} för klassificering.')

    # ── Relationer ───────────────────────────────────────────────────
    partner_id = fields.Many2one(
        'res.partner', string='Partner', ondelete='set null', index=True)
    calendar_event_id = fields.Many2one(
        'calendar.event', string='Kalenderhändelse', ondelete='set null')

    # ── Triage / klassificering ──────────────────────────────────────
    status = fields.Selection([
        ('new', 'Ny'),
        ('classified', 'Klassificerad'),
        ('processed', 'Bearbetad'),
        ('ignored', 'Avfärdad'),
    ], string='Status', default='new', index=True)
    category = fields.Selection([
        ('newsletter', 'Nyhetsbrev'),
        ('invoice', 'Faktura'),
        ('meeting_invite', 'Mötesinbjudan'),
        ('support', 'Support'),
        ('project', 'Projekt'),
        ('personal', 'Personlig'),
        ('other', 'Övrigt'),
    ], string='Kategori')
    action_needed = fields.Boolean('Kräver åtgärd', default=False)
    # `interest_score` mäter INTRESSE — hur mycket innehållet berör
    # användaren — INTE vikt (tool-call-quality D5). Mätt i drift: ett
    # nyhetsbrev fick 5 och en faktura 1, så en fråga om "viktigaste mail"
    # rangordnade nyhetsbreven först.
    #
    # Vikten räknas i stället ur signalerna som registreras i
    # `_register_hook()` (`_okf_register_importance`): action_needed,
    # follow_up_at, partner_id.
    interest_score = fields.Float(
        'Intressepoäng (0–10)', default=0.0,
        help='Hur mycket innehållet berör användaren — INTE hur viktigt '
             'det är. För vikt, se vikt-signalerna (kräver åtgärd, '
             'förfallodatum, kund).')
    teams_invite = fields.Boolean('Teams-inbjudan', default=False)
    reply_suggested = fields.Boolean('Svarsförslag', default=False)
    object_link_candidate = fields.Text(
        'Objektkandidat (JSON)',
        help='{"model": ..., "id": ..., "confidence": ...} — används i Skiva 2.')
    notes = fields.Text('Anteckningar')

    # ── Minnessynk (mail-memory-sync) ────────────────────────────────
    # Markör för om mailens minne (OKF + AGE-nod + SENT_BY-kant) är
    # byggt. Rådgivande: reparationen verifierar vad som faktiskt finns.
    memory_synced_at = fields.Datetime(
        'Minne synkat', readonly=True,
        help='Tidpunkt då OKF-koncept, graf-nod och kant alla lyckats.')
    memory_state = fields.Selection([
        ('pending', 'Väntar'),
        ('synced', 'Synkad'),
        ('failed', 'Misslyckad'),
    ], string='Minnesstatus', default='pending', index=True,
        help='pending = inte byggt än; synced = komplett; '
             'failed = ett steg kastade (kräver åtgärd/reparation).')

    _sql_constraints = [
        ('unique_user_message',
         'unique(user_id, message_id)',
         'Message already ingested for this user!'),
    ]

    # ── Livscykel ────────────────────────────────────────────────────

    def action_mark_processed(self):
        self.write({'status': 'processed'})
        return True

    def action_mark_ignored(self):
        self.write({'status': 'ignored'})
        return True

    def action_reclassify(self):
        self.write({'status': 'new', 'notes': False})
        self._process_new_for_user(self.env.user)
        return True

    # ── Ingest ───────────────────────────────────────────────────────

    @api.model
    def _ingest_message(self, normalized_dict, user=None, raw_bytes=None):
        """Gemensam ingestion för normaliserade mail.

        normalized_dict: samma form som pollerns _normalize_message
        (message_id, subject, from_, to_, date, body_text, body_html,
        attachments, folder, thread_refs). Används av IMAP-pollen
        (Skiva 1) och mailgatewayen (Skiva 2).

        raw_bytes: meddelandets råbytes, om anroparen har dem. De används
        för `.eml`-arkivering och trådmatchning och släpps när metoden
        returnerar — de bärs aldrig genom pipelinen (INC-2026-10-19).
        """
        user = user or self.env.user
        message_id = (normalized_dict.get('message_id') or '').strip() \
            or normalized_dict.get('dedup_key') or ''
        if not message_id:
            return self.env['user_mail_ai.mail']
        existing = self.search([
            ('user_id', '=', user.id),
            ('message_id', '=', message_id),
        ], limit=1)
        if existing:
            return existing

        from_header = normalized_dict.get('from_') or ''
        partner = self._resolve_partner(
            from_header, normalized_dict.get('from_name'))

        record = self.create({
            'user_id': user.id,
            'message_id': message_id,
            'subject': (normalized_dict.get('subject') or '')[:250],
            'from_email': self._extract_email(from_header),
            'from_name': (normalized_dict.get('from_name') or '')[:120],
            'partner_id': partner.id if partner else False,
            'received_at': self._parse_received_at(normalized_dict.get('date')),
            'folder': normalized_dict.get('folder', 'INBOX'),
            'attachments_info': json.dumps(
                normalized_dict.get('attachments') or []),
            'status': 'new',
        })

        # Rå .eml som källa till sanningen (klassificerare + teams-handler).
        # Bytesen kan komma in via parametern (mailgatewayen) eller från
        # pollerns `raw_sink`-kö (`_stash_raw`), som fylldes medan de ännu
        # fanns i handen.
        if not raw_bytes:
            raw_bytes = self._pop_stashed_raw(message_id)
        if raw_bytes:
            self.env['ir.attachment'].create({
                'name': (record.subject or 'email')[:120] + '.eml',
                'datas': base64.b64encode(raw_bytes).decode(),
                'mimetype': 'message/rfc822',
                'res_model': 'user_mail_ai.mail',
                'res_id': record.id,
            })
            raw_bytes = None

        # ── Skiva 2: källa + objekt + tråd-matchning ──
        extra = {
            'source_folder': normalized_dict.get('folder', 'INBOX'),
            'reply_needed': True,
            'awaiting_reply': False,
        }
        if normalized_dict.get('uid'):
            extra['source_uid'] = normalized_dict['uid']
        if normalized_dict.get('raw_message_id'):
            extra['raw_message_id'] = normalized_dict['raw_message_id']
        if normalized_dict.get('object_model') and \
                normalized_dict.get('object_res_id'):
            extra['object_model'] = normalized_dict['object_model']
            extra['object_res_id'] = normalized_dict['object_res_id']
        # Deterministisk tråd-matchning (References/In-Reply-To) — starkare
        # än LLM-kandidaten, bevaras i _classify. Referenserna bärs som
        # korta strängar i det normaliserade mailet, så vi slipper parsa om
        # hela meddelandet här.
        if not extra.get('object_model'):
            refs = normalized_dict.get('thread_refs')
            if refs is None and raw_bytes:
                # Bakåtkompatibelt: anropare som skickar råbytes men inte
                # thread_refs (t.ex. mailgatewayen) får referenserna härifrån.
                try:
                    parsed = BytesParser(policy=policy.default).parsebytes(
                        raw_bytes)
                    refs = []
                    for header in ('References', 'In-Reply-To'):
                        val = parsed.get(header) or ''
                        refs += re.findall(r'<[^>]+>', str(val))
                except Exception:
                    refs = []
            if refs:
                cand = self._find_object_by_refs(refs)
                if cand:
                    extra['object_link_candidate'] = json.dumps(cand)
        if extra:
            record.write(extra)

        # OKF-arkiv: sätt bara dirty-flaggan. Indexeraren (cron_okf_index_dirty)
        # arkiverar via mixinen — ingen LLM, ingen filoperation i ingest.
        # Den gamla vägen (`create_from_mail`) embeddade synkront här och
        # bröt mot okf-indexable-mixins krav att inget AI-arbete sker i
        # create() (mail-okf-indexing D1).
        record._set_okf_dirty()

        # Graf: :MailMessage-noden skrivs av den gemensamma graf-skrivvägen,
        # driven av postens dirty-flagga — inte synkront här (D1/spec).
        # Markören sätts när indexeraren har byggt minnet.
        record.write({'memory_state': 'pending'})
        return record

    def _sync_graph_node(self):
        """Skapa/uppdatera :MailMessage-noden + SENT_BY-kanten.

        Idempotent (MATCH...SET / MERGE). Returnerar True om steget
        lyckades, False om grafen inte är tillgänglig eller kastar —
        ingestion ska aldrig blockeras av grafen.
        """
        self.ensure_one()
        try:
            defn = self.env['graph.node.definition'].search([
                ('model_id.model', '=', 'user_mail_ai.mail'),
                ('graph_label', '=', 'MailMessage'),
            ], limit=1)
            if not defn:
                return False
            defn._upsert_node(self)
            defn._create_edges(self)
            return True
        except Exception as e:
            _logger.warning(
                'Graph node sync failed for %s: %s', self.subject, e)
            return False

    @api.model
    def _ingest_mail_message(self, message):
        """Ingestera ett mail.message (mailgateway/catchall) → triage.

        Mailet har redan ett objekt (model/res_id) — object-koppling sätts
        direkt, ingen HITL-promotion behövs. Ägaren härleds ur objektet.
        """
        if not message or message.message_type != 'email':
            return False
        # LOOP-SKYDD (okf-object-mail-index D5): metoden kan anropas direkt
        # (tester, framtida bryggor), inte bara via `_maybe_ingest()`. Utan
        # den här kontrollen blev vårt eget svar ett ärende — och
        # `reply_needed` är True som default, så svaret födde ett nytt
        # svarsförslag: en oändlig kedja.
        #
        # `_maybe_ingest()` har samma kontroll; den här är det oberoende
        # lagret som gör skyddet till en egenskap hos metoden, inte hos
        # anroparen.
        if self.env.context.get('user_mail_ai_no_ingest'):
            return False
        if message.author_id:
            internal = self.env['res.users'].search(
                [('partner_id', '=', message.author_id.id)], limit=1)
            if internal:
                return False
        msg_id = message.message_id or 'msg:%s' % message.id
        existing = self.search([
            ('user_id', 'in', self.env['res.users'].search([]).ids),
            ('message_id', '=', msg_id),
        ], limit=1)
        if existing:
            return existing
        owner = self._resolve_owner(message)
        if not owner:
            # Ingen ägare (t.ex. objekt utan user_id, ingen mottagare i Odoo)
            # → ingen triage; mailet finns redan på objektets chatter.
            return False
        body_text = ''
        try:
            from odoo.tools.mail import html2plaintext
            body_text = html2plaintext(message.body or '') or ''
        except Exception:
            body_text = ''
        norm = {
            'message_id': msg_id,
            'subject': message.subject or '',
            'from_': message.email_from or '',
            'from_name': message.author_id.name or '',
            'date': str(message.date or ''),
            'body_text': body_text,
            'body_html': message.body or '',
            'attachments': [
                {'filename': a.name, 'content_type': a.mimetype}
                for a in message.attachment_ids],
            'folder': 'mailgateway',
            'raw_message_id': message.id,
            'object_model': message.model,
            'object_res_id': message.res_id,
        }
        return self._ingest_message(norm, user=owner)

    def _resolve_owner(self, message):
        """Ägare för mailgateway-mail: objektets user_id, annars mottagare."""
        if message.model and message.res_id:
            try:
                obj = self.env[message.model].browse(message.res_id)
                if 'user_id' in obj._fields and obj.user_id:
                    return obj.user_id
                # `project.task` bär `user_ids` (many2many), inte `user_id`.
                # Utan den här grenen fick ett catchall-mail på en uppgift
                # ingen ägare → ingen triage, trots att uppgiften har
                # tilldelade. Första tilldelade äger mailet.
                if 'user_ids' in obj._fields and obj.user_ids:
                    return obj.user_ids[:1]
            except Exception:
                pass
        # Mottagarens partner → användare
        recipient = message.partner_ids[:1]
        if recipient:
            user = self.env['res.users'].search(
                [('partner_id', '=', recipient.id)], limit=1)
            if user:
                return user
        return False

    @staticmethod
    def _extract_email(from_header):
        if not from_header:
            return ''
        m = re.search(r'[\w.+-]+@[\w-]+\.[\w.]+', from_header)
        return m.group(0) if m else from_header.strip()

    def _resolve_partner(self, from_header, from_name=None):
        """Hitta/skapa res.partner från avsändaren (skill_mail_partner-mönstret)."""
        email = self._extract_email(from_header)
        if not email:
            return self.env['res.partner']
        Partner = self.env['res.partner'].sudo()
        partner = Partner.search([
            '|', ('email', '=ilike', email),
            ('email_normalized', '=ilike', email),
        ], limit=1)
        if partner:
            return partner
        name = (from_name or '').strip()
        if not name:
            m = re.match(r'^([^<]+)', from_header or '')
            name = m.group(1).strip() if m else ''
        name = re.sub(r'[<>"]', '', name).strip()
        if name:
            partner = Partner.search([
                ('name', 'ilike', name), ('is_company', '=', True),
            ], limit=1)
        if partner:
            return partner
        return Partner.create({
            'name': name or email.split('@')[0],
            'email': email,
            'is_company': False,
        })

    @staticmethod
    def _parse_received_at(date_str):
        if not date_str:
            return fields.Datetime.now()
        try:
            dt = parsedate_to_datetime(date_str)
            if dt.tzinfo:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt
        except Exception:
            return fields.Datetime.now()

    # ── Pipeline ─────────────────────────────────────────────────────

    @api.model
    def _process_new_for_user(self, user):
        """Klassificera nya records → dispatch → nudge (rate-limited).

        Efterbearbetningen är åldersgrindad (`_dispatch_is_stale`): mail
        äldre än `user_mail_ai.dispatch_max_age_days` klassificeras men
        ÅTGÄRDAS inte. Utan grinden replayade en återstartad poller åtta
        månaders automation mot verkligheten — kalenderhändelser, IMAP-
        flyttar och svarsutkast för mail som redan är historia.
        """
        records = self.search([
            ('user_id', '=', user.id), ('status', '=', 'new')])
        nudges = []
        max_drafts = self._max_drafts_per_cycle()
        drafted = 0
        stale = 0
        for rec in records:
            # Gammalt mail: INGEN LLM-klassificering, ingen efterbearbetning.
            #
            # Grinden låg först efter `_classify()`, vilket gjorde att ett
            # mail från maj ändå kostade ett LLM-anrop för att få en
            # kategori ingen agerar på. Det var hela poängen med
            # åldersgrinden: 7 809 historiska mail × ~1 450 tokens = ren
            # slöseri. De ska vara SÖKBARA, inte kategoriserade.
            #
            # `status='processed'` (inte 'classified') gör att
            # OKF-indexeraren plockar upp dem — se `_OKF_READY_STATUSES`
            # i user_mail_ai_okf.py. `category` lämnas tom; brusfiltrets
            # `category == 'newsletter'`-regel hoppar då inte över dem i
            # förtid, vilket är rätt: vi VET inte att de är nyhetsbrev.
            if rec._dispatch_is_stale():
                rec.write({
                    'status': 'processed',
                    'notes': (rec.notes + '\n' if rec.notes else '') +
                             'Endast indexerad: äldre än %s dagar, '
                             'ingen klassificering.'
                             % rec._dispatch_max_age_days(),
                })
                stale += 1
                continue
            rec._classify()
            if rec.status != 'classified':
                continue
            if rec.teams_invite:
                try:
                    rec._handle_teams_invite()
                except Exception as e:
                    _logger.error('Teams handler failed for %s: %s',
                                  rec.subject, e)
                    rec.write({'status': 'classified',
                               'notes': 'Teams-fel: %s' % e})
                continue
            # Regel-utvärdering (Skiva 3) — högt prioriterad regel kan
            # short-circuiter (ignore/move/draft/handoff).
            handled, nudged = rec._after_classify()
            if nudged:
                nudges.append(rec)
            if handled:
                continue
            # Nyhetsbrev → mapp (HITL första gången, sedan autonomt)
            if rec.category == 'newsletter':
                rec._maybe_move_newsletter()
                continue
            # Specialist-routing (handoff)
            if rec._try_handoff():
                continue
            # Promotion (objektkandidat) → HITL
            if rec.object_link_candidate and not rec.promotion_hitl_id:
                rec._propose_promotion()
                continue
            # Proaktivt svarsutkast (begränsat per cykel)
            if rec.reply_suggested and \
                    (rec.interest_score or 0) >= self._draft_threshold() \
                    and drafted < max_drafts:
                if rec._maybe_draft_reply():
                    drafted += 1
            # Flagga + nudge
            rec._flag_action_mail()
            if rec.action_needed or \
                    (rec.interest_score or 0) >= self._nudge_threshold():
                nudges.append(rec)
        if nudges:
            self._nudge_user(user, nudges)
        if stale:
            _logger.info(
                'Mail dispatch: %d av %d mail var äldre än %s dagar — '
                'klassificerade men ej åtgärdade.',
                stale, len(records), self._dispatch_max_age_days())
        return len(records)

    @api.model
    def _draft_threshold(self):
        # #if VERSION >= "20.0"
        param = self.env['ir.config_parameter'].sudo().get_str(
            'user_mail_ai.draft_threshold', '6.0')
        # #else
        param = self.env['ir.config_parameter'].sudo().get_param(
            'user_mail_ai.draft_threshold', '6.0')
        # #endif
        try:
            return float(param)
        except Exception:
            return 6.0

    @api.model
    def _max_drafts_per_cycle(self):
        # #if VERSION >= "20.0"
        param = self.env['ir.config_parameter'].sudo().get_str(
            'user_mail_ai.max_drafts_per_cycle', '5')
        # #else
        param = self.env['ir.config_parameter'].sudo().get_param(
            'user_mail_ai.max_drafts_per_cycle', '5')
        # #endif
        try:
            return int(param)
        except Exception:
            return 5

    @api.model
    def _nudge_threshold(self):
        # #if VERSION >= "20.0"
        param = self.env['ir.config_parameter'].sudo().get_str(
            'user_mail_ai.nudge_threshold', '7.0')
        # #else
        param = self.env['ir.config_parameter'].sudo().get_param(
            'user_mail_ai.nudge_threshold', '7.0')
        # #endif
        try:
            return float(param)
        except Exception:
            return 7.0

    # ── Åldersgrind för efterbearbetning ─────────────────────────────

    @api.model
    def _dispatch_max_age_days(self):
        """Hur gamla mail som får gå genom den FULLA efterbearbetningen.

        VARFÖR (2026-11-11): IMAP-pollern låg nere 25 okt–11 nov. När den
        startades igen låg 8 215 obearbetade mail i INBOX — varav 7 809
        hade anlänt före 25 okt, alltså månader gamla. Den ursprungliga
        koden körde HELA efterbearbetningen på varje klassificerat mail,
        oavsett ålder: `_handle_teams_invite` skapade kalenderhändelser av
        åtta månader gamla mötesinbjudningar, `_maybe_move_newsletter`
        flyttade mail i den verkliga brevlådan, och `_try_handoff` startade
        specialist-coworkers på döda ärenden.

        Ett mail från maj har inget åtgärdsbehov kvar — det är
        referensmaterial. Det ska klassificeras och indexeras, aldrig
        ageras på.

        Returnerar antal dagar, eller None = ingen grind (bearbeta allt).
        `0` stänger av grinden helt (allt är "gammalt" ⇒ bara klassificera).
        """
        raw = self.env['ir.config_parameter'].sudo().get_param(
            'user_mail_ai.dispatch_max_age_days', '14')
        if raw in ('', 'none', 'None', False):
            return None
        try:
            days = int(raw)
        except (TypeError, ValueError):
            return 14
        return max(0, days)

    def _dispatch_is_stale(self):
        """True när mailet är för gammalt för att ÅTGÄRDAS på.

        Bara efterbearbetningen grindas. Klassificering och OKF-indexering
        körs alltid — de är läsoperationer som gör historiken sökbar.

        Mail utan `received_at` behandlas som färska: att gissa "gammalt"
        vore att tyst hoppa över något som kan kräva svar.
        """
        self.ensure_one()
        max_age = self._dispatch_max_age_days()
        if max_age is None:
            return False
        if not self.received_at:
            return False
        from datetime import timedelta
        cutoff = fields.Datetime.now() - timedelta(days=max_age)
        return self.received_at < cutoff

    # ── Klassificering ───────────────────────────────────────────────

    def _assistant(self):
        """Användarens hjälpreda (ai_coworker_id) eller default Mail-hjälpredan."""
        user = self.env.user
        if user.ai_coworker_id:
            return user.ai_coworker_id
        default = self.env.ref(
            'user_mail_ai.coworker_mail_assistant', raise_if_not_found=False)
        if default:
            return default
        return self.env['ai.coworker'].search(
            [('name', 'ilike', 'Mail-hjälpredan')], limit=1)

    @staticmethod
    def _strip_nul(text):
        """Ta bort NUL-tecken (U+0000) ur en sträng.

        PostgreSQL tillåter aldrig NUL i `text` — psycopg2 fäller
        `ValueError: A string literal cannot contain NUL (0x00) characters`
        redan innan frågan når servern. En mejlkropp kan innehålla NUL på
        riktigt: MIME-parsern (`email.policy.default`) returnerar dem som
        de är, och verktygsutskick (t.ex. inloggningslänkar med
        `&token\x00<nummer>`) bär dem i klartext.

        FYND 2026-10-27: `user_mail_ai.mail,9185` ("Sign in to Perplexity")
        bar två NUL i body. OKF-cronen kraschade 84 gånger på rad —
        `_write_okf_fields()` skickar body rakt in i rå SQL — och posten
        blockerade kön varje varv eftersom `okf_dirty` aldrig rensades.

        Saneringen hör här, vid källan: allt som läser body (OKF-indexering,
        LLM-promptar, sammanfattningar) får samma garanterat NUL-fria text.
        """
        if not text:
            return text
        return text.replace('\x00', '')

    def _get_body_text(self, max_chars=3000):
        """Body-text ur råa .eml-bilagan (triage lagrar inte body)."""
        att = self.env['ir.attachment'].search([
            ('res_model', '=', 'user_mail_ai.mail'),
            ('res_id', '=', self.id),
        ], limit=1)
        if not att or not att.datas:
            return ''
        try:
            msg = BytesParser(policy=policy.default).parsebytes(
                base64.b64decode(att.datas))
        except Exception:
            return ''
        texts = []
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() == 'text/plain':
                    try:
                        texts.append(part.get_content() or '')
                    except Exception:
                        pass
        else:
            try:
                texts.append(msg.get_content() or '')
            except Exception:
                pass
        return self._strip_nul('\n'.join(texts))[:max_chars]

    def _detect_teams_invite(self):
        """Deterministisk Teams-detektering: .ics/text-calendar + nyckelord."""
        subj = (self.subject or '').lower()
        if any(k in subj for k in _TEAMS_KEYWORDS):
            return True
        try:
            atts = json.loads(self.attachments_info or '[]')
        except Exception:
            atts = []
        for a in atts:
            fn = (a.get('filename') or '').lower()
            ct = (a.get('content_type') or '').lower()
            if fn.endswith('.ics') or ct == 'text/calendar':
                return True
        return False

    def _build_classification_prompt(self):
        return (
            "Du klassificerar ett inkommande mail för en personlig "
            "mail-hjälpreda. Svara ENDAST med JSON, ingen annan text:\n"
            '{\n'
            '  "category": "newsletter|invoice|meeting_invite|support|'
            'project|personal|other",\n'
            '  "action_needed": true|false,\n'
            '  "interest_score": 0-10,\n'
            '  "teams_invite": true|false,\n'
            '  "object_link_candidate": null eller '
            '{"model": "...", "id": 123, "confidence": 0.0-1.0},\n'
            '  "reply_suggested": true|false\n'
            '}\n\n'
            'Mail:\n'
            'Från: %s\n'
            'Ämne: %s\n'
            'Datum: %s\n'
            'Bilagor: %s\n'
            'Innehåll:\n%s'
        ) % (
            self.from_email or self.from_name or '?',
            self.subject or '',
            self.received_at or '',
            self.attachments_info or '[]',
            self._get_body_text(),
        )

    def _store_importance_components(self):
        """Skriv vikten och dess orsaker till `interest_components`.

        VARFÖR (mail-digest-quality 1.1): `interest_score` mäter INTRESSE —
        hur mycket innehållet berör användaren — inte vikt. Fältets egen
        help-text säger det, och mätt i drift fick ett nyhetsbrev 5 medan en
        faktura fick 1. En fråga om "viktigaste mail" rangordnade därför
        nyhetsbreven först.

        Vikten räknas i stället ur signalerna som `ai.okf.mixin` registrerat
        för modellen (`action_needed`, `follow_up_at`, `partner_id`).
        `_okf_importance_of()` ger `(score, [orsak, ...])` — vi sparar BÅDA,
        eftersom en rankning utan orsak inte går att försvara. Det var hela
        problemet: `interest_components` var NULL för samtliga 3 515 rader,
        så ingen kunde se varfor ett mail hamnade högt.

        Best-effort: får aldrig fälla klassificeringen.
        """
        self.ensure_one()
        try:
            if 'ai.okf.mixin' not in self.env:
                return False
            score, reasons = self.env['ai.okf.mixin']._okf_importance_of(self)
            payload = {
                'importance': score,
                'reasons': list(reasons),
                # Intresset sparas bredvid, men BIDRAR INTE till vikten.
                # Att blanda dem var ursprungsfelet.
                'interest_score': float(self.interest_score or 0.0),
            }
            self.write({'interest_components': json.dumps(payload)})
            return True
        except Exception as e:  # noqa: BLE001 — får ej fälla klassificeringen
            _logger.warning(
                'Kunde inte spara vikt-komponenter för %s: %s', self.id, e)
            return False

    @staticmethod
    def _parse_classification_json(text):
        if not text:
            return {}
        text = text.strip()
        try:
            return json.loads(text)
        except Exception:
            m = re.search(r'\{.*\}', text, re.DOTALL)
            if m:
                try:
                    return json.loads(m.group(0))
                except Exception:
                    pass
        return {}

    def _classify(self):
        """Zero-shot-klassificering (en LLM-call) + deterministisk Teams-detektering."""
        self.ensure_one()
        if self.status != 'new':
            return False
        teams_det = self._detect_teams_invite()

        data = {}
        provider = model = None
        if ProviderFactory is not None:
            try:
                provider, model = ProviderFactory.from_coworker(
                    self._assistant())
            except Exception as e:
                _logger.warning('Provider resolution failed: %s', e)
        if not provider or not model:
            # Ingen provider → spara deterministisk detektering, försök igen nästa cykel
            if teams_det:
                self.write({'teams_invite': True, 'status': 'classified'})
                return True
            self.write({'notes': 'Ingen provider/modell konfigurerad '
                                 '(ai_agent_core.default_model_id).'})
            return False

        model_name = model.api_name or model.name
        try:
            resp = asyncio.run(provider.chat(
                model_name,
                [Message(role=Role.USER,
                         content=self._build_classification_prompt())],
                temperature=0.0,
                max_tokens=600,
            ))
            data = self._parse_classification_json(resp.text)
        except Exception as e:
            _logger.error('Classification call failed for %s: %s',
                          self.subject, e)
            self.write({'notes': 'Klassificering misslyckades: %s' % e})
            return False

        try:
            category = data.get('category')
            valid_categories = [c[0] for c in self._fields['category'].selection]
            if category not in valid_categories:
                category = 'other'
            teams_llm = bool(data.get('teams_invite'))
            object_candidate = data.get('object_link_candidate') or None
            self.write({
                'category': category,
                'action_needed': bool(data.get('action_needed')),
                'interest_score': float(data.get('interest_score') or 0.0),
                'teams_invite': bool(teams_det or teams_llm),
                'object_link_candidate': (
                    json.dumps(object_candidate) if object_candidate else False),
                'reply_suggested': bool(data.get('reply_suggested')),
                'matched_rules': json.dumps(
                    data.get('matched_rules') or []),
                'status': 'classified',
            })
            # Vikten skrivs separat (mail-digest-quality 1.1). Den räknas ur
            # signalerna, inte ur LLM:ens intressepoäng — fältets help-text
            # säger uttryckligen att intresse inte är vikt.
            self._store_importance_components()
        except Exception as e:
            _logger.error('Classification store failed for %s: %s',
                          self.subject, e)
            self.write({'notes': 'Klassificering misslyckades: %s' % e})
            return False

        # Deterministisk tråd-matchning vinner över LLM-kandidaten.
        # MÅSTE köras efter write ovan (som kan ha satt/raderat kandidaten
        # från LLM-svaret) — annars kan en LLM-nolla skriva över en säker
        # References/In-Reply-To-matchning (confidence 1.0).
        self._apply_thread_candidate()
        return True

    def _apply_thread_candidate(self):
        """Skriv deterministisk tråd-kandidat över LLM-kandidaten (per record).

        Anropas efter klassificerings-write. Tyst om ingen rå .eml finns
        (catchall-mail har redan objekt) eller ingen tråd matchar.
        """
        for rec in self:
            cand = rec._thread_candidate()
            if cand and not rec.object_model:
                rec.write({'object_link_candidate': json.dumps(cand)})
        return True

    # ── Teams-inbjudan → calendar.event ──────────────────────────────

    def _parse_raw_mail(self):
        """Parsa råa .eml-bilagan → (msg, body_text)."""
        att = self.env['ir.attachment'].search([
            ('res_model', '=', 'user_mail_ai.mail'),
            ('res_id', '=', self.id),
        ], limit=1)
        if not att or not att.datas:
            return None, ''
        try:
            msg = BytesParser(policy=policy.default).parsebytes(
                base64.b64decode(att.datas))
        except Exception:
            return None, ''
        body_text = ''
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() == 'text/plain':
                    try:
                        body_text = part.get_content() or ''
                        break
                    except Exception:
                        pass
        else:
            try:
                body_text = msg.get_content() or ''
            except Exception:
                pass
        return msg, body_text

    def _extract_invite_fallback(self, body_text):
        """Regex-fallback: datum/tid + Teams-URL när .ics saknas."""
        summary = self.subject or 'Möte'
        desc = ''
        m = re.search(r'https://teams\.microsoft\.com/\S+', body_text or '')
        if m:
            desc = m.group(0)
        # ISO-datum: 2026-08-10 14:00 eller 2026-08-10T14:00
        m = re.search(
            r'(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})', body_text or '')
        if not m:
            m = re.search(
                r'(\d{2})/(\d{2})/(\d{4})[ ,]?(\d{2}):(\d{2})', body_text or '')
        if not m:
            return None, None, summary, desc, None
        if len(m.groups()) == 5 and m.group(3).isdigit() and int(m.group(3)) > 31:
            # YYYY-MM-DD HH:MM
            start = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                             int(m.group(4)), int(m.group(5)))
        else:
            # MM/DD/YYYY HH:MM
            start = datetime(int(m.group(3)), int(m.group(1)), int(m.group(2)),
                             int(m.group(4)), int(m.group(5)))
        return start, start + timedelta(hours=1), summary, desc, None

    @staticmethod
    def _to_naive_dt(value):
        if isinstance(value, datetime):
            if value.tzinfo:
                return value.astimezone(timezone.utc).replace(tzinfo=None)
            return value
        if isinstance(value, date):
            return datetime.combine(value, datetime.min.time())
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(
                    value.replace('Z', '+00:00')
                ).astimezone(timezone.utc).replace(tzinfo=None)
            except Exception:
                return None
        return None

    def _handle_teams_invite(self):
        """Skapa calendar.event från inbjudan (.ics → fallback regex)."""
        self.ensure_one()
        if self.calendar_event_id:
            return self.calendar_event_id
        if not self.teams_invite:
            return False

        msg, body_text = self._parse_raw_mail()
        start = stop = summary = desc = organizer_email = None
        if msg is not None:
            for part in msg.walk():
                fn = part.get_filename() or ''
                if fn.lower().endswith('.ics') or \
                        part.get_content_type() == 'text/calendar':
                    try:
                        cal = icalendar.Calendar.from_ical(part.get_content())
                    except Exception as e:
                        _logger.warning('ICS parse failed for %s: %s',
                                        self.subject, e)
                        break
                    for comp in cal.walk():
                        if comp.name == 'VEVENT':
                            summary = str(comp.get('summary')
                                          or self.subject or 'Möte')
                            desc = str(comp.get('description') or '')
                            dtstart = comp.get('dtstart')
                            dtend = comp.get('dtend')
                            if dtstart is not None:
                                start = dtstart.dt
                            if dtend is not None:
                                stop = dtend.dt
                            org = comp.get('organizer')
                            if org:
                                organizer_email = str(org).replace('mailto:', '')
                    break

        if start is None:
            start, stop, summary, desc, organizer_email = \
                self._extract_invite_fallback(body_text)
        if start is None:
            self.write({'status': 'classified',
                        'notes': 'Kunde inte tolka inbjudan.'})
            return False

        start_dt = self._to_naive_dt(start)
        stop_dt = self._to_naive_dt(stop) if stop else (
            start_dt + timedelta(hours=1))
        if start_dt is None:
            self.write({'status': 'classified',
                        'notes': 'Kunde inte tolka starttid.'})
            return False

        event = self.env['calendar.event'].with_user(self.user_id).create({
            'name': (summary or self.subject or 'Möte')[:200],
            'start': start_dt,
            'stop': stop_dt,
            'user_id': self.user_id.id,
            'description': desc or '',
        })
        if organizer_email:
            partner = self._resolve_partner(organizer_email)
            if partner:
                event.write({'partner_ids': [(4, partner.id)]})

        # Chatter + notis på eventet
        event.message_post(
            body='Skapad av Mail-hjälpredan från mail: <b>%s</b> (%s)'
                 % (self.subject or '', self.from_email or '?'),
            message_type='comment')
        event.message_post(
            body='Mail-hjälpredan lade in din mötesinbjudan i kalendern.',
            message_type='notification',
            partner_ids=[self.user_id.partner_id.id])
        self.write({'calendar_event_id': event.id, 'status': 'processed'})
        return event

    # ── Nudge ────────────────────────────────────────────────────────

    def _after_classify(self):
        """Hook efter klassificering — Skiva 3 (regler) överlagrar.

        Returns (handled, nudged): handled=True short-circuiter
        default-pipelinen; nudged=True lägger till i nudges.
        """
        return False, False

    def _nudge_user(self, user, records):
        """En notis per cykel (rate-limit) + Discuss-DM från bot (best-effort)."""
        if not records:
            return
        lines = []
        cat_map = dict(self._fields['category'].selection)
        for r in records[:5]:
            lines.append(
                '- <b>%s</b> (%s) — %s'
                % (r.subject or '(ingen rubrik)', r.from_email or '?',
                   cat_map.get(r.category, r.category or 'oklassad')))
        body = ('Mail-hjälpredan: %d mail väntar på uppmärksamhet.<br/>%s'
                % (len(records), '<br/>'.join(lines)))
        # Notis postas på den första triage-posten (self kan vara tom i
        # @api.model-kontext — message_post kräver ett record med mail.thread).
        primary = records[0]
        try:
            primary.sudo().message_post(
                body=body, message_type='notification',
                partner_ids=[user.partner_id.id])
        except Exception as e:
            _logger.warning('Nudge notification failed: %s', e)
        try:
            self._discuss_dm(user, body)
        except Exception as e:
            _logger.warning('Nudge discuss DM failed: %s', e)

    def _discuss_dm(self, user, body):
        """Privat Discuss-meddelande från hjälpredans bot-användare."""
        coworker = self._assistant()
        if not coworker:
            return
        chat_it = coworker.init_type_ids.filtered(
            lambda it: it.init_type == 'chat' and it.enabled)[:1]
        if not chat_it:
            return
        if not chat_it.chat_user_id:
            chat_it._ensure_chat_user()
        bot_user = chat_it.chat_user_id
        if not bot_user:
            return
        channel = self.env['discuss.channel'].sudo().search([
            ('channel_type', '=', 'chat'),
            ('channel_partner_ids', 'in', [bot_user.partner_id.id]),
            ('channel_partner_ids', 'in', [user.partner_id.id]),
        ], limit=1)
        if not channel:
            channel = self.env['discuss.channel'].sudo().create({
                'name': 'Mail-hjälpredan',
                'channel_type': 'chat',
                'channel_partner_ids': [
                    (6, 0, [bot_user.partner_id.id, user.partner_id.id])],
            })
        channel.sudo().message_post(
            body=body, message_type='comment',
            author_id=bot_user.partner_id.id)

    # ══════════════════════════════════════════════════════════════
    # SKIVA 2 — interaktion: promotion, utkast, mappar, routing
    # ══════════════════════════════════════════════════════════════

    # ── Råbytes-kö (pollerns raw_sink → ingest) ────────────────────
    #
    # Pollern anropar `_on_new_message_raw` med råbytesen medan de ännu
    # finns i handen. De läggs här och plockas upp av `_ingest_message`
    # millisekunder senare, i samma poll. Kön är avsiktligt liten och
    # töms på allt som inte konsumerats när poll-körningen är slut —
    # annars vore den bara en ny plats att läcka minne på.

    _RAW_STASH = {}
    _RAW_STASH_MAX = 64

    @api.model
    def _stash_raw(self, message_id, raw_bytes):
        """Lägg råbytes på kö för nästa `_ingest_message`."""
        if not message_id:
            return
        if len(self._RAW_STASH) >= self._RAW_STASH_MAX:
            # Skyddsnät: kön ska aldrig växa. Äldsta posten släpps.
            self._RAW_STASH.pop(next(iter(self._RAW_STASH)), None)
        self._RAW_STASH[message_id] = raw_bytes

    @api.model
    def _pop_stashed_raw(self, message_id):
        """Ta ut (och glöm) råbytes för ett message_id."""
        return self._RAW_STASH.pop(message_id, None)

    @api.model
    def _clear_raw_stash(self):
        """Töm kön — anropas när en poll-körning är slut."""
        self._RAW_STASH.clear()

    # ── Tråd-matchning (deterministisk objektkoppling) ──────────────

    def _find_object_by_refs(self, refs):
        """References/In-Reply-To-lista → mail.message.message_id → (model, res_id).

        Tar referenserna direkt, så anroparen slipper parsa om meddelandet.
        """
        for ref in refs or []:
            m = self.env['mail.message'].search(
                [('message_id', '=', ref)], limit=1)
            if m and m.model and m.res_id:
                return {
                    'model': m.model, 'res_id': m.res_id,
                    'confidence': 1.0, 'source': 'thread',
                }
        return None

    def _find_object_by_thread(self, parsed_msg):
        """References/In-Reply-To → mail.message.message_id → (model, res_id)."""
        refs = []
        for header in ('References', 'In-Reply-To'):
            val = parsed_msg.get(header) or ''
            refs += re.findall(r'<[^>]+>', val)
        return self._find_object_by_refs(refs)

    def _thread_candidate(self):
        """Återberäkna tråd-kandidaten från råa eml (för _classify-överlagring)."""
        att = self.env['ir.attachment'].search([
            ('res_model', '=', 'user_mail_ai.mail'),
            ('res_id', '=', self.id)], limit=1)
        if not att or not att.datas:
            return None
        try:
            parsed = BytesParser(policy=policy.default).parsebytes(
                base64.b64decode(att.datas))
        except Exception:
            return None
        return self._find_object_by_thread(parsed)

    # ── Promotion (mail → objekt, HITL-gat) ─────────────────────────

    def _propose_promotion(self):
        """Skapa HITL-request: koppla in mail i objektet (synligt för följare)."""
        self.ensure_one()
        if self.promotion_hitl_id and \
                self.promotion_hitl_id.state == 'asked':
            return self.promotion_hitl_id
        try:
            cand = json.loads(self.object_link_candidate or 'null')
        except Exception:
            cand = None
        if not cand or not cand.get('model') or not cand.get('res_id'):
            return False
        coworker = self._assistant()
        if not coworker:
            return False
        hitl = coworker._request_hitl(
            'promote_mail',
            'Koppla in mail "%s" från %s i %s #%s? '
            '(synligt för alla följare)'
            % (self.subject or '', self.from_email or '?',
               cand.get('model'), cand.get('res_id')),
            context={
                'model': cand.get('model'), 'res_id': cand.get('res_id'),
                'mail_id': self.id,
                'signal': cand.get('source', 'llm'),
                'confidence': cand.get('confidence', 0.0),
            },
            risk_level='high',
            user_id=self.user_id.id,
        )
        self.write({'promotion_hitl_id': hitl.id})
        return hitl

    def _do_promotion(self):
        """Godkänd promotion → mail.message på objektets chatter (utan att skicka)."""
        self.ensure_one()
        try:
            cand = json.loads(self.object_link_candidate or 'null')
        except Exception:
            cand = None
        if not cand or not cand.get('model') or not cand.get('res_id'):
            self.write({'status': 'classified',
                        'notes': 'Promotion saknade objekt.'})
            return False
        msg, body_text = self._parse_raw_mail()
        body_html = ''
        if msg is not None:
            for part in msg.walk():
                if part.get_content_type() == 'text/html':
                    try:
                        body_html = part.get_content() or ''
                        break
                    except Exception:
                        pass
        body_html = body_html or (
            '<p>%s</p>' % (body_text or '').replace('\n', '<br/>'))
        message = self.env['mail.message'].sudo().create({
            'model': cand['model'],
            'res_id': cand['res_id'],
            'body': body_html,
            'author_id': self.partner_id.id if self.partner_id else False,
            'email_from': self.from_email or False,
            'message_type': 'email',
            'subtype_id': self.env.ref(
                'mail.mt_comment', raise_if_not_found=False).id or False,
            'message_id': self.message_id or False,
        })
        # Bilagor ur råa eml → ir.attachment på meddelandet
        att_ids = []
        if msg is not None:
            for part in msg.walk():
                fn = part.get_filename()
                if not fn:
                    continue
                payload = part.get_payload(decode=True)
                if not payload:
                    continue
                att = self.env['ir.attachment'].sudo().create({
                    'name': fn,
                    'datas': base64.b64encode(payload).decode(),
                    'mimetype': part.get_content_type()
                    or 'application/octet-stream',
                    'res_model': 'mail.message',
                    'res_id': message.id,
                })
                att_ids.append(att.id)
        if att_ids:
            message.write({'attachment_ids': [(6, 0, att_ids)]})
        self.write({
            'status': 'processed',
            'object_model': cand['model'],
            'object_res_id': cand['res_id'],
            'notes': 'Promoterad till %s #%s'
                     % (cand['model'], cand['res_id']),
        })
        return True

    # ── Objektskapande (create_object / create_activity, HITL-gat) ──

    def _create_object(self, rule):
        """Create an Odoo object from the mail per the rule's action_config.

        Thin dispatcher: the target model and field values are declarative
        (action_config), not hardcoded per object type. Returns True when an
        object was created or a HITL proposal was raised.
        """
        self.ensure_one()
        cfg = rule._parse_config()
        model = cfg.get('model')
        if not model or model not in self.env:
            _logger.warning(
                'create_object: unknown model %s (rule %s)', model, rule.name)
            return False

        # ① LLM-extracted fields (name/description) — best effort
        fields_vals = self._llm_extract_fields(
            cfg.get('llm_fields') or {}, model=model)

        # ② Partner (link or create company + contact)
        partner = self._resolve_sender_partner(cfg.get('partner') or {})

        # ③ Merge defaults + LLM + partner
        vals = dict(cfg.get('defaults') or {})
        vals.update(fields_vals)
        if partner and 'partner_id' in self.env[model]._fields:
            vals['partner_id'] = partner.id

        # ④ HITL gate — always while the rule is in probe mode
        if cfg.get('hitl', True):
            return self._propose_object_creation(rule, model, vals)

        return self._do_create_object(rule, model, vals, cfg)

    def _create_activity(self, res_model, res_id, acfg):
        """Schedule a mail.activity on an existing object.

        The activity owner is always the mail owner (self.user_id) — in a
        cron run env.user is OdooBot, which would put the activity in the
        wrong user's to-do list.
        """
        self.ensure_one()
        if not acfg or not res_model or not res_id:
            return self.env['mail.activity']
        atype = self.env['mail.activity.type'].search(
            [('name', '=ilike', acfg.get('type', 'To-Do'))], limit=1)
        if not atype:
            atype = self.env.ref(
                'mail.mail_activity_data_todo', raise_if_not_found=False)
        deadline = fields.Date.today() + timedelta(
            days=int(acfg.get('deadline_days', 2)))
        owner = self.user_id if acfg.get('user', 'owner') == 'owner' \
            else self.env.user
        # mail.activity.res_model_id is NOT NULL — resolve it explicitly,
        # create() does not derive it from the res_model string.
        model_rec = self.env['ir.model']._get(res_model)
        return self.env['mail.activity'].with_user(self.user_id).create({
            'res_model': res_model,
            'res_model_id': model_rec.id if model_rec else False,
            'res_id': res_id,
            'activity_type_id': atype.id if atype else False,
            'summary': acfg.get('summary') or 'Follow up mail',
            'note': acfg.get('note') or (
                '<p>Från mail: %s</p>' % (self.subject or '')),
            'user_id': owner.id,
            'date_deadline': deadline,
        })

    def _create_activity_on_object(self, rule):
        """Standalone create_activity action: activity on an existing object.

        The target is the mail's linked object (object_link_candidate or
        object_model/object_res_id).
        """
        self.ensure_one()
        cfg = rule._parse_config()
        model = cfg.get('model')
        res_id = cfg.get('res_id')
        if not model or not res_id:
            cand = self._linked_object()
            if not cand:
                _logger.warning(
                    'create_activity: no linked object for mail %s '
                    '(rule %s)', self.subject, rule.name)
                return False
            model = cand.get('model')
            res_id = cand.get('res_id')
        if not model or model not in self.env or not res_id:
            _logger.warning(
                'create_activity: unknown model %s (rule %s)', model, rule.name)
            return False
        if not self.env[model].browse(res_id).exists():
            _logger.warning(
                'create_activity: %s #%s does not exist (rule %s)',
                model, res_id, rule.name)
            return False
        if cfg.get('hitl', True):
            return self._propose_activity(rule, model, res_id, cfg)
        self._create_activity(model, res_id, cfg.get('activity') or {})
        return True

    def _linked_object(self):
        """Return {model, res_id} for the mail's linked object, or None."""
        self.ensure_one()
        if self.object_model and self.object_res_id:
            return {'model': self.object_model, 'res_id': self.object_res_id}
        try:
            cand = json.loads(self.object_link_candidate or 'null')
        except Exception:
            cand = None
        if cand and cand.get('model') and cand.get('res_id'):
            return {'model': cand['model'], 'res_id': cand['res_id']}
        return None

    def _is_free_mail(self, domain):
        """True when the domain belongs to a free mail provider.

        Prevents creating a bogus "company" for every private individual.
        """
        return (domain or '').strip().lower() in _FREE_MAIL_DOMAINS

    def _resolve_sender_partner(self, pcfg):
        """Find or create res.partner for the sender.

        mode:
          'link'           — only link if the partner exists (else none)
          'create'         — always create
          'link_or_create' — link if possible, else create (default)
        """
        self.ensure_one()
        if not pcfg or not self.from_email:
            return self.env['res.partner']
        mode = pcfg.get('mode', 'link_or_create')
        email = (self.from_email or '').strip().lower()
        Partner = self.env['res.partner'].with_user(self.user_id)

        # 1. Exact e-mail match (case-insensitive)
        partner = Partner.search([('email', '=ilike', email)], limit=1)
        if partner:
            return partner
        if mode == 'link':
            return self.env['res.partner']

        # 2. Create: company from domain + contact from sender
        name = self.from_name or email.split('@')[0]
        company = self.env['res.partner']
        if pcfg.get('create_company', True):
            domain = email.split('@')[-1]
            if domain and not self._is_free_mail(domain):
                company = Partner.search([
                    ('is_company', '=', True),
                    ('email', '=ilike', '%@' + domain),
                ], limit=1)
                if not company:
                    company = Partner.create({
                        'name': domain.split('.')[0].title(),
                        'is_company': True,
                    })
        vals = {'name': name, 'email': email}
        if company:
            vals['parent_id'] = company.id
        if pcfg.get('contact_from_sender', True):
            return Partner.create(vals)
        return company or self.env['res.partner']

    def _llm_extract_fields(self, schema, model=None):
        """Extract object fields from the mail with a targeted LLM call.

        Best effort: on any failure an empty dict is returned so the object
        is still created from action_config.defaults.
        """
        self.ensure_one()
        if not schema:
            return {}
        provider = model_rec = None
        if ProviderFactory is not None:
            try:
                provider, model_rec = ProviderFactory.from_coworker(
                    self._assistant())
            except Exception:
                provider = model_rec = None
        if not provider or not model_rec:
            return {}
        prompt = (
            'Extrahera fält för ett %s från mailet nedan. Svara ENDAST med '
            'JSON, ingen annan text.\n'
            'Fält: %s\n\nFrån: %s\nÄmne: %s\n\n%s'
            % (model or self.object_model or 'objekt', json.dumps(schema),
               self.from_email or '?', self.subject or '',
               self._get_body_text(3000)))
        try:
            resp = asyncio.run(provider.chat(
                model_rec.api_name or model_rec.name,
                [Message(role=Role.USER, content=prompt)],
                temperature=0.0, max_tokens=600,
            ))
            data = self._parse_classification_json(resp.text)
        except Exception as e:
            _logger.warning(
                'LLM field extraction failed for %s: %s', self.subject, e)
            return {}
        if not isinstance(data, dict):
            return {}
        # Only keep keys the caller asked for
        return {k: v for k, v in data.items() if k in schema}

    def _filter_vals(self, model, vals):
        """Drop keys not present in the target model's _fields."""
        valid = self.env[model]._fields
        return {k: v for k, v in vals.items() if k in valid}

    def _find_duplicate(self, model, vals, days=30):
        """Find an existing object matching this mail (dedup, 30 days).

        Currently implemented for helpdesk.ticket: same partner_email +
        name created within the window.
        """
        self.ensure_one()
        if model != 'helpdesk.ticket':
            return self.env[model]
        name = vals.get('name')
        email = self.from_email
        if not name or not email:
            return self.env[model]
        cutoff = fields.Datetime.now() - timedelta(days=days)
        return self.env[model].with_user(self.user_id).search([
            ('partner_email', '=ilike', email),
            ('name', '=', name),
            ('create_date', '>=', cutoff),
        ], limit=1)

    def _do_create_object(self, rule, model, vals, cfg=None):
        """Create the object, attach the mail and schedule the activity.

        ``cfg`` defaults to the rule's own action_config, so callers cannot
        silently lose the rule defaults by passing an empty dict.
        """
        self.ensure_one()
        if cfg is None:
            cfg = rule._parse_config() if rule else {}
        if model not in self.env:
            _logger.warning(
                'create_object: unknown model %s (rule %s)', model, rule.name)
            return False
        vals = self._filter_vals(model, vals)

        # Dedup: link the mail to an existing object instead of duplicating
        duplicate = self._find_duplicate(model, vals)
        if duplicate:
            self._link_mail_to_object(model, duplicate.id)
            self.write({
                'status': 'processed',
                'object_model': model,
                'object_res_id': duplicate.id,
                'notes': 'Länkad till befintligt %s #%s (regel: %s).'
                         % (model, duplicate.id, rule.name),
            })
            return True

        # helpdesk.ticket: configurable team, fallback to the first team
        if model == 'helpdesk.ticket' and not vals.get('team_id'):
            team = self.env['helpdesk.ticket.team'].search([], limit=1)
            if team:
                vals['team_id'] = team.id
                _logger.warning(
                    'user_mail_ai.rule %s: no team_id in action_config — '
                    'using the first team (%s)', rule.id, team.id)

        # Required fields without a default: fall back to the mail itself so
        # the object is still created when LLM extraction yields nothing.
        if model == 'helpdesk.ticket' and not vals.get('description'):
            vals['description'] = self._mail_as_html()

        # Owner: models with a required user_id (joplin.note) must be owned
        # by the mail owner — never by env.user (OdooBot in cron).
        if 'user_id' in self.env[model]._fields and not vals.get('user_id'):
            vals['user_id'] = self.user_id.id

        # Required text fields with no default (joplin.note.title): fall back
        # to the mail subject so a failed LLM extraction cannot abort the
        # create with a NOT NULL violation.
        for fname in ('title', 'name'):
            fld = self.env[model]._fields.get(fname)
            if fld and fld.required and not vals.get(fname):
                vals[fname] = self._fallback_text(fname)

        try:
            obj = self.env[model].with_user(self.user_id).create(vals)
        except Exception as e:
            _logger.error(
                'create_object failed for %s (%s, rule %s): %s',
                self.subject, model, rule.name, e)
            self.write({'notes': 'Objektskapande misslyckades (%s): %s'
                                 % (model, e)})
            return False

        self._link_mail_to_object(model, obj.id)
        self._create_activity(model, obj.id, cfg.get('activity') or {})
        self.write({
            'status': 'processed',
            'object_model': model,
            'object_res_id': obj.id,
            'notes': 'Skapade %s #%s (regel: %s).'
                     % (model, obj.id, rule.name),
        })
        return True

    def _mail_as_html(self):
        """Render the mail body as HTML (fallback for required fields)."""
        self.ensure_one()
        msg, body_text = self._parse_raw_mail()
        if msg is not None:
            for part in msg.walk():
                if part.get_content_type() == 'text/html':
                    try:
                        return part.get_content() or ''
                    except Exception:
                        pass
        return '<p>%s</p>' % (body_text or '').replace('\n', '<br/>')

    def _fallback_text(self, fname):
        """Fallback for a required text field the LLM did not fill.

        Keeps create_object from aborting on a NOT NULL violation when the
        extraction returns nothing (e.g. joplin.note.title).
        """
        self.ensure_one()
        subject = (self.subject or '').strip()
        if subject:
            return subject
        return 'Mail från %s' % (self.from_email or 'okänd avsändare')

    def _link_mail_to_object(self, model, res_id):
        """Post the mail as a mail.message on the object's chatter."""
        self.ensure_one()
        body_html = self._mail_as_html()
        try:
            self.env['mail.message'].sudo().create({
                'model': model,
                'res_id': res_id,
                'body': body_html,
                'author_id': self.partner_id.id if self.partner_id else False,
                'email_from': self.from_email or False,
                'message_type': 'email',
                'subtype_id': self.env.ref(
                    'mail.mt_comment', raise_if_not_found=False).id or False,
                'message_id': self.message_id or False,
            })
        except Exception as e:
            _logger.warning(
                'Link mail to %s #%s failed: %s', model, res_id, e)
        return True

    def _propose_object_creation(self, rule, model, vals):
        """Raise a HITL request for creating the object (probe mode)."""
        self.ensure_one()
        coworker = self._assistant()
        if not coworker:
            return False
        hitl = coworker._request_hitl(
            'create_object',
            'Skapa %s från mail "%s" (%s)?'
            % (model, self.subject or '', self.from_email or '?'),
            context={
                'model': model,
                'mail_id': self.id,
                'rule_id': rule.id,
                'vals': self._json_safe(vals),
            },
            risk_level='high',
            user_id=self.user_id.id,
        )
        return bool(hitl)

    def _propose_activity(self, rule, model, res_id, cfg):
        """Raise a HITL request for scheduling an activity (probe mode)."""
        self.ensure_one()
        coworker = self._assistant()
        if not coworker:
            return False
        hitl = coworker._request_hitl(
            'create_activity',
            'Lägg aktivitet på %s #%s från mail "%s"?'
            % (model, res_id, self.subject or ''),
            context={
                'model': model,
                'res_id': res_id,
                'mail_id': self.id,
                'rule_id': rule.id,
                'activity': cfg.get('activity') or {},
            },
            risk_level='high',
            user_id=self.user_id.id,
        )
        return bool(hitl)

    def _do_create_object_from_hitl(self, hitl):
        """HITL dispatch: approved create_object → create it."""
        self.ensure_one()
        try:
            ctx = json.loads(hitl.context or '{}')
        except Exception:
            ctx = {}
        model = ctx.get('model')
        vals = ctx.get('vals') or {}
        rule = self.env['user_mail_ai.rule'].browse(
            ctx.get('rule_id')) if ctx.get('rule_id') else False
        cfg = rule._parse_config() if rule else {}
        return self._do_create_object(rule, model, vals, cfg)

    def _do_create_activity_from_hitl(self, hitl):
        """HITL dispatch: approved create_activity → schedule it."""
        self.ensure_one()
        try:
            ctx = json.loads(hitl.context or '{}')
        except Exception:
            ctx = {}
        model = ctx.get('model')
        res_id = ctx.get('res_id')
        if not model or not res_id:
            return False
        self._create_activity(model, res_id, ctx.get('activity') or {})
        return True

    @staticmethod
    def _json_safe(vals):
        """Make vals JSON-serialisable (recordsets → ids)."""
        safe = {}
        for key, value in (vals or {}).items():
            if isinstance(value, models.BaseModel):
                safe[key] = value.id
            else:
                safe[key] = value
        return safe

    # ── Svarsutkast (proaktivt, IMAP-Drafts) ────────────────────────

    def _maybe_draft_reply(self):
        """Skapa svarsutkast i användarens IMAP-Drafts (om inget finns)."""
        self.ensure_one()
        if self.draft_uid:
            return False
        provider = model = None
        if ProviderFactory is not None:
            try:
                provider, model = ProviderFactory.from_coworker(
                    self._assistant())
            except Exception:
                provider = model = None
        if not provider or not model:
            return False
        model_name = model.api_name or model.name
        prompt = (
            'Skriv ett kort, professionellt svarsutkast på detta mail. '
            'Svara ENDAST med själva svaret — ingen inledning, ingen '
            'signering.\n\nFrån: %s\nÄmne: %s\n\n%s'
            % (self.from_email or '?', self.subject or '',
               self._get_body_text(3000)))
        try:
            resp = asyncio.run(provider.chat(
                model_name,
                [Message(role=Role.USER, content=prompt)],
                temperature=0.4, max_tokens=800,
            ))
        except Exception as e:
            _logger.error('Draft generation failed for %s: %s',
                          self.subject, e)
            return False
        reply_text = (resp.text or '').strip()
        if not reply_text:
            return False
        imap = self.env['user.mail.imap'].with_user(self.user_id)
        try:
            res = imap.action_append_draft(
                self.from_email or '',
                'Re: %s' % (self.subject or ''),
                reply_text,
                in_reply_to=self.message_id or False,
            )
        except Exception as e:
            _logger.error('Draft append failed for %s: %s', self.subject, e)
            return False
        self.write({
            'draft_folder': res.get('folder', 'Drafts'),
            'draft_uid': res.get('uid') or False,
            'reply_draft': reply_text,
            'notes': 'Svarsutkast skapat i %s.' % res.get('folder', 'Drafts'),
        })
        return True

    def action_suggest_send(self):
        """HITL: skicka utkastet via användarens SMTP-credentials."""
        self.ensure_one()
        if not self.draft_uid and not self.reply_draft:
            return False
        if self.send_hitl_id and self.send_hitl_id.state == 'asked':
            return self.send_hitl_id
        coworker = self._assistant()
        if not coworker:
            return False
        hitl = coworker._request_hitl(
            'send_reply',
            'Skicka svarsutkastet till %s ("%s")?'
            % (self.from_email or '?', self.subject or ''),
            context={
                'mail_id': self.id,
                'draft_folder': self.draft_folder or 'Drafts',
                'draft_uid': self.draft_uid or 0,
            },
            risk_level='high',
            user_id=self.user_id.id,
        )
        self.write({'send_hitl_id': hitl.id})
        return hitl

    def _do_send_reply(self, hitl=None):
        """Godkänt skick: hämta utkastet → SMTP (användarens konto)."""
        self.ensure_one()
        folder = self.draft_folder or 'Drafts'
        uid = self.draft_uid
        if hitl:
            try:
                ctx = json.loads(hitl.context or '{}')
            except Exception:
                ctx = {}
            folder = ctx.get('draft_folder') or folder
            uid = ctx.get('draft_uid') or uid
        if not uid:
            # Inget IMAP-utkast — använd genererat utkast-text
            if self.reply_draft:
                imap = self.env['user.mail.imap'].with_user(self.user_id)
                imap.action_send_mail(
                    self.from_email or '', 'Re: %s' % (self.subject or ''),
                    self.reply_draft)
                self.write({'status': 'processed', 'reply_needed': False,
                            'awaiting_reply': True,
                            'notes': 'Svar skickat (genererat utkast).'})
                return True
            return False
        imap = self.env['user.mail.imap'].with_user(self.user_id)
        raw = imap.action_fetch_draft_raw(folder, uid)
        if not raw:
            self.write({'notes': 'Kunde inte hämta utkastet för skick.'})
            return False
        parsed = BytesParser(policy=policy.default).parsebytes(raw)
        to = str(parsed.get('To', self.from_email or ''))
        subject = str(parsed.get('Subject', ''))
        body = ''
        if parsed.is_multipart():
            for part in parsed.walk():
                if part.get_content_type() == 'text/plain':
                    try:
                        body = part.get_content() or ''
                        break
                    except Exception:
                        pass
        else:
            try:
                body = parsed.get_content() or ''
            except Exception:
                body = ''
        imap.action_send_mail(to, subject, body)
        self.write({'status': 'processed', 'reply_needed': False,
                    'awaiting_reply': True,
                    'notes': 'Svar skickat via HITL.'})
        return True

    def _do_reply_in_thread(self, hitl=None):
        """Catchall-mail: svara Odoo-nativt i tråden (message_post, parent_id)."""
        self.ensure_one()
        if not self.raw_message_id or not self.object_model \
                or not self.object_res_id:
            return False
        reply_text = self.reply_draft
        if not reply_text:
            provider = model = None
            if ProviderFactory is not None:
                try:
                    provider, model = ProviderFactory.from_coworker(
                        self._assistant())
                except Exception:
                    provider = model = None
            if provider and model:
                try:
                    resp = asyncio.run(provider.chat(
                        model.api_name or model.name,
                        [Message(role=Role.USER, content=(
                            'Skriv ett kort, professionellt svar på detta '
                            'mail. Svara ENDAST med själva svaret.\n\n'
                            'Från: %s\nÄmne: %s\n\n%s'
                            % (self.from_email or '?', self.subject or '',
                               self._get_body_text(3000))))],
                        temperature=0.4, max_tokens=800))
                    reply_text = (resp.text or '').strip()
                except Exception:
                    reply_text = ''
        if not reply_text:
            return False

        # ── ATTRIBUTION (okf-object-mail-index D5) ──────────────────
        # `with_user(self.user_id)` BEHÅLLS — det är vad som ger access
        # till objektet, och access styrs av kontexten, inte av author.
        # Men `author_id` sätts UTTRYCKLIGEN till assistenten: Odoos
        # `_message_compute_author()` faller annars tillbaka på
        # `self.env.user.partner_id`, alltså mailens ÄGARE.
        #
        # Utan detta stod AI:ns formuleringar som människans egna ord i
        # chatter — och frågan "vem sa att vi skulle rotera nyckeln?"
        # besvarades med ett namn på någon som aldrig sagt det. Det är
        # värre än att AI-text ligger i indexet.
        coworker = self._assistant()
        partner = coworker._ensure_partner() if coworker else None
        if not partner:
            # Ingen tyst fallback till ägaren: då vore attributionen fel
            # igen, och felet skulle vara osynligt.
            _logger.warning(
                'Reply in thread for mail %s skipped: assistant has no '
                'partner — refusing to attribute AI text to the owner.',
                self.id)
            return False

        obj = self.env[self.object_model].browse(self.object_res_id)
        obj.with_user(self.user_id).with_context(
            # Loop-skyddet blir OBEROENDE av avsändaren (D5). Att förlita sig
            # på "är avsändaren intern?" var att använda ett filter som råkar
            # fungera — det slutar göra det när attributionen ändras.
            user_mail_ai_no_ingest=True,
        ).message_post(
            body='<p>%s</p>' % reply_text.replace('\n', '<br/>'),
            subject='Re: %s' % (self.subject or ''),
            parent_id=self.raw_message_id.id,
            message_type='comment',
            subtype_xmlid='mail.mt_comment',
            author_id=partner.id,
        )
        self.write({'status': 'processed', 'reply_needed': False,
                    'awaiting_reply': True,
                    'notes': 'Svar postat i tråden (%s #%s).'
                             % (self.object_model, self.object_res_id)})
        return True

    def action_reply_in_thread(self):
        """Knapp (catchall-mail): skapa HITL för svar i Odoo-tråden."""
        self.ensure_one()
        if self.send_hitl_id and self.send_hitl_id.state == 'asked':
            return self.send_hitl_id
        coworker = self._assistant()
        if not coworker:
            return False
        hitl = coworker._request_hitl(
            'send_reply',
            'Svara i tråden på %s #%s ("%s")?'
            % (self.object_model or '?', self.object_res_id or '?',
               self.subject or ''),
            context={'mail_id': self.id, 'in_thread': True},
            risk_level='high',
            user_id=self.user_id.id,
        )
        self.write({'send_hitl_id': hitl.id})
        return hitl

    # ── Mappar & flaggor ────────────────────────────────────────────

    def _maybe_move_newsletter(self):
        """Nyhetsbrev: första gången HITL (standing-rule-fråga), sedan autonomt."""
        self.ensure_one()
        user = self.user_id
        if not user.ai_newsletter_move_enabled:
            existing = self.env['ai.coworker.hitl'].search([
                ('user_id', '=', user.id),
                ('action_type', '=', 'newsletter_move_rule'),
                ('state', '=', 'asked'),
            ], limit=1)
            if not existing:
                coworker = self._assistant()
                if coworker:
                    coworker._request_hitl(
                        'newsletter_move_rule',
                        'Flytta nyhetsbrev till AI/Newsletters automatiskt? '
                        '(t.ex. "%s" från %s)'
                        % (self.subject or '', self.from_email or '?'),
                        context={'model': self._name, 'res_id': self.id},
                        risk_level='safe',
                        user_id=user.id,
                    )
            return False
        return self._move_to_ai_newsletters()

    def _move_to_ai_newsletters(self):
        """Flytta till AI/Newsletters (loggat, reversibelt)."""
        self.ensure_one()
        if not self.source_uid:
            return False
        imap = self.env['user.mail.imap'].with_user(self.user_id)
        try:
            imap.action_ensure_folder('AI/Newsletters')
            imap.action_move(self.source_folder or 'INBOX',
                             [self.source_uid], 'AI/Newsletters')
        except Exception as e:
            _logger.warning('Newsletter move failed for %s: %s',
                            self.subject, e)
            return False
        self.write({
            'folder': 'AI/Newsletters',
            'status': 'processed',
            'notes': 'Flyttad till AI/Newsletters.',
        })
        return True

    def action_move_back(self):
        """Reversibilitet: flytta tillbaka till INBOX."""
        self.ensure_one()
        if not self.source_uid:
            return False
        imap = self.env['user.mail.imap'].with_user(self.user_id)
        try:
            imap.action_move('AI/Newsletters', [self.source_uid], 'INBOX')
        except Exception as e:
            _logger.warning('Move back failed for %s: %s', self.subject, e)
            return False
        self.write({'folder': 'INBOX', 'status': 'classified',
                    'notes': 'Flyttad tillbaka till INBOX.'})
        return True

    def _flag_action_mail(self):
        """\\Flagged för action-mail (synlig i alla klienter)."""
        self.ensure_one()
        if not self.source_uid:
            return False
        important = self.action_needed or \
            (self.interest_score or 0) >= self._nudge_threshold()
        if not important:
            return False
        imap = self.env['user.mail.imap'].with_user(self.user_id)
        try:
            imap.action_set_flag(self.source_folder or 'INBOX',
                                 [self.source_uid], 'flagged', True)
        except Exception as e:
            _logger.warning('Flag failed for %s: %s', self.subject, e)
            return False
        return True

    # ── Specialist-routing (handoff) ────────────────────────────────

    def _try_handoff(self):
        """Delegera till aktiv specialist-coworker (data-driven routing)."""
        self.ensure_one()
        if not self.category:
            return False
        routing = self.env['user_mail_ai.routing'].search([
            ('category', '=', self.category),
            ('active', '=', True),
        ], limit=1)
        if not routing or not routing.coworker_id:
            return False
        specialist = routing.coworker_id
        if specialist.status != 'active':
            return False
        try:
            prompt = (
                'Behandla detta mail: kategori=%s, från=%s, ämne=%s.\n\n%s'
                % (self.category, self.from_email or '?',
                   self.subject or '', self._get_body_text(4000)))
            specialist.with_user(self.user_id).run(prompt=prompt)
            self.write({'handoff_coworker_id': specialist.id,
                        'handoff_state': 'handed_off'})
            return True
        except Exception as e:
            _logger.error('Handoff failed for %s: %s', self.subject, e)
            self.write({'handoff_state': 'failed',
                        'notes': 'Handoff misslyckades: %s' % e})
            return False
