# -*- coding: utf-8 -*-
"""Catchall/Discuss-ingestion + OKF-kontrakt för mail.message.

Två ansvar i samma fil (samma modell):

1. **Ingest-hook** (`create`): mail som Odoo fångat (mailgateway) → triage.
   Filtrering:
   - message_type='email' + icke-intern subtype (kommentarer/notiser skippas)
   - avsändare får inte vara en intern användare (våra egna svar skippas)
   - hjälpredans egna posts sätts med context-flaggan user_mail_ai_no_ingest
   - Message-ID-dedup skyddar mot dubbel med IMAP-pollen (Skiva 1)

2. **OKF-kontrakt** (`ai.okf.mixin`): catchall-mailen (info@ → crm.lead)
   blir sökbar kunskap i Odoo Mind. Ägs av FÖRETAGET (delad brevlåda),
   till skillnad från `user_mail_ai.mail` (privat brevlåda, ägs av
   användaren). Access följer källdokumentet (`model`/`res_id`), inte
   mottagarlistan — samma modell som Odoos egen `mail.message._search()`.

VARFÖR `_inherit` och inte core-patch: Odoo tillåter att en brygga utökar
en core-modell utan att röra core. `bridges`-specen kräver att domän-core
förblir ren, och `mail` är Odoo-core.
"""

import json
import logging

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

#: Parameternamn för den registrerade affärsobjektlistan. Samma mönster som
#: `_okf_register_importance` — bryggan deklarerar sin domän, kärnan förblir
#: domän-agnostisk. Ligger i ir.config_parameter så listan överlever omstart
#: och delas mellan workers.
BUSINESS_MODELS_PARAM = 'user_mail_ai.okf_business_models'

#: Affärsobjekt som bär kunskap om en affär. Ett mail som landar på någon av
#: dessa blir företagsminne. Listan är DEFAULT — den kan överstyras via
#: `BUSINESS_MODELS_PARAM` utan kodändring.
#:
#: VARFÖR INTE "alla modeller utom en svartlista": chatter finns på nästan
#: allt, inklusive `ai.coworker.session` och `discuss.channel` — systemets
#: eget liv. En vitlista är den enda form som inte kräver att man räknar upp
#: varje teknisk modell som någon gång kan få en chatter.
_DEFAULT_BUSINESS_MODELS = (
    'crm.lead',
    'sale.order',
    'helpdesk.ticket',
    'project.task',
    'project.project',
    'account.move',
    'res.partner',
    'mrp.production',
    'repair.order',
    'calendar.event',
    'stock.picking',
    'purchase.order',
)

#: Meddelandetyper som aldrig är kunskap. `notification` = tracking,
#: `auto_comment` = ack-mekanik, `user_notification` = per-mottagare,
#: `email_outgoing` = massutskick (annat scope).
_NON_KNOWLEDGE_TYPES = frozenset((
    'notification', 'auto_comment', 'user_notification', 'email_outgoing',
))

#: Lokala adresser som bara en maskin skickar ifrån. En cron-rapport från
#: `root@` är systemets eget liv — den blir ett `crm.lead`, ett
#: `mail.message` och, sedan `okf-object-mail-index`, ett koncept.
#:
#: MÄTT I DRIFT 2026-11-12: 82 `mail.message` från `root@vertel.se` hade
#: skapat 1 358 `crm.lead` — och de två FÖRSTA koncepten som den nya
#: indexeringen producerade var just cron-rapporter. Filtret fångade dem
#: inte: de är `message_type='email'`, har icke-intern subtype och sitter på
#: ett affärsobjekt. Alla tre villkoren var sanna. Det som saknades var att
#: avsändaren inte är en människa.
#:
#: VARFÖR INTE "innehåller 'noreply'": `noreply@e-avrop.com` är en riktig
#: affärskontakt — upphandlingstjänsten har skapat 26 opportunities i den här
#: databasen. Att avvisa den på namnet hade tystat en kund. Listan nedrar
#: därför LOKALA maskinadresser (RFC 2142), inte ordet "noreply".
_MACHINE_LOCALPARTS = frozenset((
    'root', 'postmaster', 'mailer-daemon', 'mailer_daemon', 'daemon',
    'cron', 'nobody', 'www-data', 'apache', 'nginx',
))

#: Domäner vars avsändare är rapporter om systemet, inte korrespondens.
#: `dmarcreport@microsoft.com` / `noreply-dmarc-support@google.com` är
#: automatiska aggregeringar — de bär ingen affär.
_MACHINE_DOMAINS = frozenset((
    'dmarc', 'google.com',
))

#: Lokaldelar som INTE gör avsändaren till en maskin, även om de ser ut
#: som `noreply`. Affärssystem skickar från dessa och de är riktiga kunder.
_NOT_MACHINE_LOCALPARTS = frozenset((
    'noreply', 'no-reply', 'donotreply', 'do-not-reply', 'notifications',
    'notification', 'info', 'support', 'sales', 'kontakt',
))


def _is_machine_sender(email_from):
    """Skickades det här mailet av en maskin, inte en människa?

    Tre signaler, alla smala med flit:

      1. Lokaldelen är en RFC 2142-rolladress för drift (`root`, `cron`).
      2. Avsändarnamnet är en cron-kommandorad (`Cron <root@host> …`).
      3. Domänen är en DMARC-aggregering.

    `noreply@<kund>` räknas INTE som maskin: en upphandlingstjänst skickar
    från `noreply@` och är en riktig affärskontakt (mätt: 26 opportunities).
    Att avvisa den vore att tysta en kund för att adressen ser teknisk ut.

    Returnerar `(True, orsak)` eller `(False, None)`.
    """
    raw = (email_from or '').strip().lower()
    if not raw:
        return False, None
    # `"Namn" <adress>` → adress
    addr = raw.rsplit('<', 1)[-1].rstrip('>') if '<' in raw else raw
    addr = addr.strip()
    local, _, domain = addr.partition('@')

    if local in _MACHINE_LOCALPARTS:
        return True, 'maskinavsändare %s' % addr
    if 'cron <' in raw or raw.startswith('cron <'):
        return True, 'cron-rapport'
    if local not in _NOT_MACHINE_LOCALPARTS:
        if domain in _MACHINE_DOMAINS or 'dmarc' in local or 'dmarc' in domain:
            return True, 'DMARC-aggregering'
    return False, None


def _okf_message_type_is_email(message_type):
    """Bara inkommande e-post är kunskap. Utgående och notiser är brus."""
    return message_type == 'email'


class MailMessageAI(models.Model):
    _name = 'mail.message'
    _inherit = ['mail.message', 'ai.okf.mixin']

    # OKF-taggar: egen relationstabell (en many2many kan inte ligga på en
    # abstrakt mixin — den ger samma tabell för alla ärvande modeller).
    okf_tags = fields.Many2many(
        'ai.okf.tag', 'mail_message_okf_tag_rel', 'res_id', 'tag_id',
        string='OKF Tags')

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        if self.env.context.get('user_mail_ai_no_ingest'):
            return records
        for rec in records:
            try:
                self._maybe_ingest(rec)
            except Exception as e:
                _logger.warning('Mail ingest hook failed (%s): %s',
                                rec.id, e)
        return records

    def _maybe_ingest(self, rec):
        """Två OBEROENDE urval över samma meddelande.

        VARFÖR TVÅ (okf-object-mail-index D2): ett enda villkor kan inte
        samtidigt säga "våra egna svar ska inte bli ärenden" och "våra egna
        svar ska bli kunskap". Den sammanblandningen gjorde frågan omöjlig
        att besvara — svaret hör till samtalet, men är inte ett ärende.

            _is_ingestable  → ska ett TRIAGE-ärende skapas?
            _is_indexable   → ska ett KONCEPT skapas (företagsminne)?

        Indexeringen är vidare: den accepterar interna avsändare och
        kommentarer. Ett meddelande som faller på ingest kan alltså ändå bli
        minne.

        Flaggan sätts HÄR och inte av mixinens `create()` (D1): mixinen
        flaggar varje nyskapad rad så snart `_okf_dirty_fields()` är icke-tom,
        och det var så `mail.message` blev 77,5 % av kön. Med
        `_okf_dirty_fields() == set()` rensar mixinen flaggan, och vi sätter
        den selektivt efteråt — exakt en väg in i indexet, med ett filter.
        """
        ingestable = rec._is_ingestable()
        indexable = rec._is_indexable()

        if indexable:
            try:
                rec._set_okf_dirty()
            except Exception as e:
                _logger.warning(
                    'OKF flag failed for mail.message %s: %s', rec.id, e)

        if not ingestable:
            return
        try:
            self.env['user_mail_ai.mail']._ingest_mail_message(rec)
        except Exception as e:
            _logger.warning('Ingest mail.message %s failed: %s', rec.id, e)

    # ── Urval 1: triage ──────────────────────────────────────────────

    def _is_ingestable(self):
        """Ska ett triage-ärende skapas? (oförändrat beteende)

        Bara inkommande e-post från en extern avsändare. Våra egna svar är
        inte ärenden.
        """
        self.ensure_one()
        if self.message_type != 'email':
            return False
        if self.subtype_id and self.subtype_id.internal:
            return False
        if not self.model or not self.res_id:
            return False
        if self.author_id:
            user = self.env['res.users'].search(
                [('partner_id', '=', self.author_id.id)], limit=1)
            if user:
                # Avsändaren är en intern användare (vårt eget svar)
                return False
        return True

    # ── Urval 2: indexering ──────────────────────────────────────────

    def _is_indexable(self):
        """Ska ett företagskoncept skapas? (vidare än triage)

        Accepterar interna avsändare och kommentarer: svaret hör till
        samtalet. Avvisar systemets eget liv — tracking, ack-mekanik,
        per-mottagar-notiser, massutskick, chatter på tekniska modeller, och
        mail som en maskin skickade (cron-rapporter, DMARC-aggregeringar).
        """
        self.ensure_one()
        if not self.model or not self.res_id:
            return False
        if self.subtype_id and self.subtype_id.internal:
            return False
        if self.message_type in _NON_KNOWLEDGE_TYPES:
            return False
        if self.env.context.get('user_mail_ai_no_ingest'):
            return False
        if self._is_assistant_authored():
            return False
        if _is_machine_sender(self.email_from)[0]:
            return False
        if self.model not in self._okf_business_models():
            return False
        return True

    def _is_assistant_authored(self):
        """Skrevs texten av en AI-medarbetare?

        Attributionsskyddet (okf-object-mail-index D5). `_post_reply_in_thread`
        postade tidigare med ägarens identitet, så ett filter på avsändare
        fångade ingenting. Nu sätts `author_id` till assistenten — men
        kontrollen finns ändå som ett OBEROENDE lager: en AI-text ska aldrig
        bli företagsminne, oavsett vilken väg den tog in.
        """
        self.ensure_one()
        if not self.author_id:
            return False
        try:
            coworker = self.env['ai.coworker'].sudo().search(
                [('partner_id', '=', self.author_id.id)], limit=1)
        except Exception:
            return False
        if coworker:
            return True
        # Fallback: assistentens partner kan finnas utan att coworker-raden
        # bär den (t.ex. en bot-användare). En partner utan koppling till en
        # människa som skrivit via chatter är i praktiken en bot.
        user = self.env['res.users'].sudo().search(
            [('partner_id', '=', self.author_id.id)], limit=1)
        return bool(user and user.login and '@coworker.' in (user.login or ''))

    @api.model
    def _okf_business_models(self):
        """Affärsobjektlistan — registrerad data, inte hårdkodad `if`.

        Läses ur ir.config_parameter så den kan ändras utan kodändring och
        delas mellan workers. Saknas den används defaultlistan.
        """
        raw = self.env['ir.config_parameter'].sudo().get_param(
            BUSINESS_MODELS_PARAM)
        if not raw:
            return set(_DEFAULT_BUSINESS_MODELS)
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            _logger.warning(
                'OKF: %s is not valid JSON (%r) — using defaults',
                BUSINESS_MODELS_PARAM, raw)
            return set(_DEFAULT_BUSINESS_MODELS)
        if not isinstance(data, list):
            return set(_DEFAULT_BUSINESS_MODELS)
        return set(data)

    @api.model
    def _okf_register_business_models(self, model_names):
        """Registrera affärsobjektlistan (kallas av bryggan vid modulladdning).

        Idempotent. Samma mönster som `ai.okf.mixin._okf_register_importance`:
        kärnan namnger aldrig en domänmodell, bryggan deklarerar sin domän.
        """
        names = sorted(set(model_names or ()))
        self.env['ir.config_parameter'].sudo().set_param(
            BUSINESS_MODELS_PARAM, json.dumps(names))
        _logger.info('OKF: business models for mail memory = %s', names)
        return True

    # ==================================================================
    # OKF-kontraktet — catchall-mailen blir kunskap
    # ==================================================================

    def _okf_body_source(self):
        """Ämne, avsändare, datum, källobjekt och brödtext.

        ÖVERRIDEN — den generiska defaulten läser alla HTML/Text-fält +
        `name`. För mail.message är `body` rätt, men `preview`,
        `record_name` och diverse chatter-metadata är brus; vi vill bara
        ha e-postens innehåll.
        """
        self.ensure_one()
        parts = []
        if self.subject:
            parts.append('Ämne: %s' % self.subject)
        if self.email_from:
            parts.append('Från: %s' % self.email_from)
        if self.date:
            parts.append('Datum: %s' % self.date)
        if self.model and self.res_id:
            parts.append('Kopplat till: %s,%s' % (self.model, self.res_id))
        if self.body:
            parts.append(self._okf_html_to_text(self.body))
        return '\n\n'.join(parts)

    def _okf_summary_source(self, owner_vals=None):
        """DETERMINISTISK sammanfattning — ingen LLM.

        Ämne + avsändare + datum + källobjekt. Catchall-mail kan vara
        många; en LLM-tur per mail vore dyrt och varierar mellan körningar.
        """
        self.ensure_one()
        bits = []
        if self.subject:
            bits.append(self.subject)
        if self.email_from:
            bits.append('från %s' % self.email_from)
        if self.date:
            bits.append('(%s)' % self.date)
        if self.model and self.res_id:
            bits.append('[%s,%s]' % (self.model, self.res_id))
        return ' '.join(bits) or None

    def _okf_dirty_fields(self):
        """TOM MÄNGD — med flit, även nu när modellen indexeras.

        Historik: modellen låg tidigare i kön med `{'body','subject'}` och
        blev 83 959 av 108 378 köade poster (77,5 %) utan att producera
        koncept någon läste (`fix-mail-search-no-hits` D2).

        Nu indexeras modellen igen (`okf-object-mail-index`), men flaggan
        sätts i `_maybe_ingest()` — inte av `write()` och inte av mixinens
        `create()`. Två skäl:

        1. **Kön ska bara innehålla affärskorrespondens.** Mixinens `create()`
           flaggar varje nyskapad rad villkorslöst så snart den här mängden
           är icke-tom. Med `set()` rensar den flaggan, och bryggan sätter
           den selektivt. Det finns då exakt EN väg in i indexet.
        2. **Meddelanden är immutabla** (RFC 5322). En `body`-redigering ska
           inte återindexera — och `_okf_skip_reason()` avför ändå poster
           vars innehåll inte får ändras.
        """
        return set()

    def _okf_concept_key(self, lang=None, owner_id=None):
        """`mail:<message_id>` — samma nyckel som user_mail_ai.mail.

        Ett brev i catchall och samma brev i en privat brevlåda är olika
        koncept (olika ägare), men samma brev routat två gånger ger samma
        nyckel → en version, inte en dubblett.
        """
        self.ensure_one()
        base = 'mail:%s' % (self.message_id or 'id:%s' % self.id)
        if owner_id:
            base = '%s,%s' % (base, owner_id)
        if lang:
            base = '%s,%s' % (base, lang)
        return base

    def _okf_owner_vals(self):
        """Catchall är delad — konceptet ägs av företaget.

        Access prövas via källdokumentet (`model`/`res_id`), inte via
        mottagarlistan (design.md D6). Ett koncept per följare skulle
        explodera (100 mail × 50 följare).
        """
        self.ensure_one()
        return {'owner_company_id': self.env.company.id}

    def _okf_artifact_type(self):
        """Bryggans egen typ — spårbar till user_mail_ai i taxonomin."""
        return 'mail'

    def _okf_skip_reason(self):
        """Brusnätet — ett SKYDDSNÄT, inte filtret.

        Filtret är `_is_indexable()`: posten blir aldrig köad om den inte
        släpps igenom där. Den här metoden fångar det som ändå tar sig in —
        en bugg i predikatet, en post skapad före ändringen, eller en
        framtida väg som sätter flaggan direkt.

        Nätet avför på SAMMA grunder som predikatet, så ett läckage blir
        synligt som "köad post utan koncept" i mätningen i stället för att
        tyst bli ett koncept.

        Returnerar en sträng = "medvetet avförd" (flaggan rensas).
        """
        self.ensure_one()
        if not self.model or not self.res_id:
            return 'inget affärsobjekt'
        if self.subtype_id and self.subtype_id.internal:
            return 'intern subtype %s' % self.subtype_id.name
        if self.message_type in _NON_KNOWLEDGE_TYPES:
            return 'message_type=%s' % (self.message_type or '?')
        if self.model not in self._okf_business_models():
            return 'teknisk modell %s' % self.model
        if self._is_assistant_authored():
            return 'AI-skrivet'
        machine, why = _is_machine_sender(self.email_from)
        if machine:
            return why
        if not (self.body or '').strip() and not (self.subject or '').strip():
            return 'tomt mail'
        return None

    def _okf_links_extra(self):
        """Länken till affärsobjektet (okf-object-mail-index D3).

        Mixinens generiska `_okf_links_source()` går igenom relationsfält
        vars comodel bär mixinen. `model` är `Char` och `res_id` är
        `Integer` — INGEN relation, alltså ingen länk. Utan den här metoden
        blir konceptet sökbart på fritext men aldrig kopplat till objektet,
        och frågan "vilka mail hör till projekt X?" kan inte besvaras trots
        att bakåtlänksindexet finns byggt.

        Formen är mixinens typade post: ref, kind, date, basis.
        """
        self.ensure_one()
        if not self.model or not self.res_id:
            return []
        return [{
            'ref': '%s,%s' % (self.model, self.res_id),
            'kind': self.model.replace('.', '_'),
            'date': None,
            'basis': 'explicit',
        }]

    # ==================================================================
    # Registrering — återinförd (okf-object-mail-index D1)
    # ==================================================================
    #
    # Modellen registrerades bort 2026-10-21 (`fix-mail-search-no-hits` D2)
    # därför att den stod för 77,5 % av kön. Den mätningen gällde HELA
    # tabellen — chatter-kommentarer, tracking, sessionsloggar. Nu är kön
    # skyddad av två saker: `_okf_dirty_fields()` är tom (mixinens create()
    # flaggar ingenting) och flaggan sätts bara av `_is_indexable()`.
    #
    # `user_mail_ai.mail` registrerar sig själv i `user_mail_ai_okf.py`.

    def _register_hook(self):
        """Deklarera affärsobjektlistan.

        Registrering, inte överridning: `_okf_indexable_models()` är
        `@api.model` på den ABSTRAKTA modellen — en överridning här hade
        ingen verkan på cronen (samma fälla som `user_mail_ai_okf.py`
        dokumenterar).
        """
        res = super()._register_hook()
        mixin = self.env['ai.okf.mixin']
        mixin._okf_register_indexable('mail.message')
        # Affärsobjektlistan deklareras som data — kärnan namnger aldrig en
        # domänmodell. Sätts varje laddning så en ändrad default slår igenom.
        self._okf_register_business_models(_DEFAULT_BUSINESS_MODELS)
        return res
