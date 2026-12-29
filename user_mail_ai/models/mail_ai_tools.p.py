# -*- coding: utf-8 -*-
"""Verktygsytan för mail-AI:n (mail-ai-prompt D4).

Varför egna verktyg och inte `odoo_call_method`: PermissionEngine stoppar
`odoo_call_method` och `odoo_unlink` HÅRT — de nekas i AUTO oavsett
registrering. Prompt-dialogen kör med signerad AUTO (prompten är mandatet),
så den enda väg som fungerar är egna ai.tool-poster vars risknivå inte är
`destructive`/`execute`.

Varje metod här är tunn: den anropar den befintliga IMAP-/kalender-logiken
och svarar med JSON-text. Logiken bor kvar i `user.mail.imap` (samma
maskin som klienten använder) — en andra implementation hade kunnat
sätta flaggor på ett sätt som klienten inte läser tillbaka.

⚠ Kontexten är användarens: verktygen körs i `env` = den anropande
användarens env, och IMAP-anslutningen bygger på `env.user.postfix_mail`.
En annan användares UID kan därför inte läsas — UID:na är bara adresser i
DEN brevlådan.
"""

import json
import logging
import re

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

#: Tak för hur många mail en prompt-dialog får arbeta över (design D5).
MAX_MAIL_PROMPT_UIDS = 80

#: Etiketter som går att sätta (samma sex som klienten).
SETTABLE_FLAGS = ('flagged', 'important', 'spam', 'todo', 'personal', 'work')

#: Arbetstid för kalenderförslag (lokal tid, timmar).
WORKDAY_START = 8
WORKDAY_END = 17


def _strip_html(html):
    """HTML → läsbar text.

    Kroppen lagras som HTML (den renderas i en iframe i detaljvyn). För en
    LLM är taggarna brus: en tabell blir 200 tecken `<td style=...>`.
    """
    if not html:
        return ''
    try:
        import odoo.tools as _tools
        return (_tools.html2plaintext(html) or '').strip()
    except Exception:  # noqa: BLE001 — fallback: regex
        return re.sub(r'<[^>]+>', ' ', html).strip()


class UserMailAiMailTools(models.AbstractModel):
    _name = 'user_mail_ai.mail.tools'
    _description = 'Mail tools for the mail AI assistant'

    # ── Läsa ──────────────────────────────────────────────────────────

    def mail_read_body(self, folder, uid):
        """Hämta ett mail: ämne, avsändare, datum och kropp som TEXT."""
        imap = self.env['user.mail.imap']
        mail = imap.action_fetch_mail(folder, int(uid))
        if not mail:
            return json.dumps({
                'error': 'Mailet kunde inte hämtas (uid %s i %s).'
                         % (uid, folder)}, ensure_ascii=False)
        return json.dumps({
            'uid': mail.get('uid'),
            'folder': folder,
            'seen': mail.get('seen'),
            'flagged': mail.get('flagged'),
            'flags': mail.get('flags') or [],
            'from': mail.get('from_'),
            'to': mail.get('to_'),
            'cc': mail.get('cc_'),
            'subject': mail.get('subject'),
            'date': mail.get('date'),
            'body': _strip_html(mail.get('body_html')),
            'attachments': [a.get('filename') for a in
                            (mail.get('attachments') or [])],
        }, ensure_ascii=False)

    # ── Flaggor och mappar ────────────────────────────────────────────

    def mail_set_flag(self, folder, uid, flag, value=True):
        """Sätt eller ta bort en etikett på ett mail."""
        if flag not in SETTABLE_FLAGS:
            return json.dumps({
                'error': 'Okänd flaggtyp: %s (tillåtna: %s)'
                         % (flag, ', '.join(SETTABLE_FLAGS))},
                ensure_ascii=False)
        self.env['user.mail.imap'].action_set_flag(
            folder, [int(uid)], flag, bool(value))
        return json.dumps({
            'ok': True, 'uid': int(uid), 'flag': flag, 'value': bool(value),
            'note': 'Flaggan är satt på servern och detaljvyns cache rensad.',
        }, ensure_ascii=False)

    def mail_move(self, folder, uid, to_folder):
        """Flytta ett mail mellan mappar."""
        if not to_folder:
            return json.dumps({'error': 'Mållapp saknas.'}, ensure_ascii=False)
        self.env['user.mail.imap'].action_move(
            folder, [int(uid)], to_folder)
        return json.dumps({
            'ok': True, 'uid': int(uid), 'from': folder, 'to': to_folder,
        }, ensure_ascii=False)

    # ── Svara och skicka ──────────────────────────────────────────────

    def mail_reply(self, folder, uid, body, send=False):
        """Svara i tråd på ett mail.

        `send=False` (default) lägger ett UTKAST i Drafts — användaren ser
        och skickar det själv. `send=True` skickar direkt.

        Defaulten är utkast: en AI som svarar på användarens vägnar utan att
        användaren läst texten är den dyraste sortens misstag (mottagaren
        märker det först).
        """
        if not (body or '').strip():
            return json.dumps({'error': 'Tom svarskropp.'}, ensure_ascii=False)
        imap = self.env['user.mail.imap']
        mail = imap.action_fetch_mail(folder, int(uid))
        if not mail:
            return json.dumps({
                'error': 'Mailet kunde inte hämtas (uid %s).' % uid},
                ensure_ascii=False)
        to = mail.get('from_') or ''
        subject = mail.get('subject') or ''
        if not subject.lower().startswith('re:'):
            subject = 'Re: ' + subject
        in_reply_to = None
        for h in mail.get('headers') or []:
            if (h.get('name') or '').lower() == 'message-id':
                in_reply_to = h.get('value')
                break

        if send:
            imap.action_send_mail(to, subject, body)
            return json.dumps({
                'ok': True, 'sent': True, 'to': to, 'subject': subject,
            }, ensure_ascii=False)
        draft = imap.action_append_draft(
            to, subject, body, in_reply_to=in_reply_to)
        return json.dumps({
            'ok': True, 'sent': False, 'to': to, 'subject': subject,
            'draft': draft,
            'note': 'Utkastet ligger i Drafts — användaren får skicka det.',
        }, ensure_ascii=False)

    def mail_send(self, to, subject, body):
        """Skicka ett nytt mail.

        Svarsflödet går via `mail_reply(folder, uid, body, send=True)` —
        där finns trådheadern (In-Reply-To) redan hämtad ur mailet. Att
        kunna skicka ett svar med bara ett Message-ID hade krävt ett
        uppslag som verktyget inte har.
        """
        if not to or not subject:
            return json.dumps({
                'error': 'Mottagare och ämne krävs.'}, ensure_ascii=False)
        self.env['user.mail.imap'].action_send_mail(to, subject, body)
        return json.dumps({
            'ok': True, 'sent': True, 'to': to, 'subject': subject,
        }, ensure_ascii=False)

    # ── Kalender ──────────────────────────────────────────────────────

    def calendar_find_slot(self, attendees=None, duration_minutes=60,
                           after=None, days=7):
        """Föreslå lediga tider i arbetsveckan (mån–fre, 08–17).

        Tittar på befintliga `calendar.event` i perioden och svarar med de
        fönster som rymmer `duration_minutes` utan att krocka. Inga
        deltagarkalendrar läses (Odoo har dem inte) — bara användarens.
        """
        from datetime import datetime, timedelta

        duration = max(15, int(duration_minutes or 60))
        span_days = max(1, min(int(days or 7), 14))
        if after:
            try:
                start = datetime.fromisoformat(str(after).replace('Z', ''))
            except ValueError:
                return json.dumps({
                    'error': 'Kunde inte tolka "after": %s' % after},
                    ensure_ascii=False)
            start = start.replace(tzinfo=None)
        else:
            start = fields.Datetime.now()
            if start.hour >= WORKDAY_END:
                start = (start + timedelta(days=1)).replace(
                    hour=WORKDAY_START, minute=0, second=0, microsecond=0)

        end = start + timedelta(days=span_days)
        events = self.env['calendar.event'].search([
            ('stop', '>=', start), ('start', '<=', end),
            ('user_id', 'in', [self.env.uid, False]),
        ])
        busy = [(e.start, e.stop) for e in events if e.start and e.stop]

        slots = []
        cursor = start.replace(second=0, microsecond=0,
                               minute=(start.minute // 30) * 30)
        limit = start + timedelta(days=span_days)
        while cursor < limit and len(slots) < 10:
            if cursor.weekday() < 5 and WORKDAY_START <= cursor.hour < WORKDAY_END:
                cand_end = cursor + timedelta(minutes=duration)
                if cand_end.hour <= WORKDAY_END or (
                        cand_end.hour == WORKDAY_END and cand_end.minute == 0):
                    if not any(cursor < b_end and cand_end > b_start
                               for b_start, b_end in busy):
                        slots.append(cursor.strftime('%Y-%m-%d %H:%M'))
            cursor += timedelta(minutes=30)

        return json.dumps({
            'duration_minutes': duration,
            'after': start.strftime('%Y-%m-%d %H:%M'),
            'attendees': attendees or [],
            'slots': slots,
            'note': 'Tiderna är användarens egen kalender (lokal tid).'
                    if slots else
                    'Inga lediga fönster hittades i perioden.',
        }, ensure_ascii=False)

    def calendar_create_event(self, title, start, stop, attendees=None,
                              description='', no_mail_to_attendees=False):
        """Skapa en kalenderhändelse och bjud in deltagarna.

        `attendees` är e-postadresser (eller kända partnernamn). En adress
        som inte finns som res.partner skapas — annars kan Odoo inte bjuda
        in den.

        `no_mail_to_attendees=True` ger en TYST bokning (ingen inbjudan
        skickas). Default är False: en bokning som någon väntar på ska
        höras till.
        """
        from odoo import Command

        if not title or not start or not stop:
            return json.dumps({
                'error': 'title, start och stop krävs.'}, ensure_ascii=False)

        partner_ids = []
        for att in attendees or []:
            att = (att or '').strip()
            if not att:
                continue
            partner = self.env['res.partner'].search(
                [('email', '=ilike', att)], limit=1)
            if not partner:
                partner = self.env['res.partner'].create({
                    'name': att.split('@')[0], 'email': att})
            partner_ids.append(partner.id)

        vals = {
            'name': title,
            'start': start,
            'stop': stop,
            'description': description or '',
            'partner_ids': [Command.set(partner_ids)],
        }
        # `no_mail_to_attendees` är en CONTEXT-nyckel i kalendern, inte ett
        # fält (calendar_attendee.py:126) — att lägga den i vals kraschar
        # med ValueError: Invalid field.
        event = self.env['calendar.event'].with_context(
            no_mail_to_attendees=bool(no_mail_to_attendees)).create(vals)
        return json.dumps({
            'ok': True,
            'event_id': event.id,
            'title': event.name,
            'start': str(event.start),
            'stop': str(event.stop),
            'attendees': [p.email for p in event.partner_ids if p.email],
            'invitation_sent': not no_mail_to_attendees,
        }, ensure_ascii=False)

    # ── Bindningen av verktygen till agenten och coworkern ────────────

    #: Verktygen som hör till mail-AI:n (ai.tool.name).
    MAIL_TOOLS = (
        'mail_read_body', 'mail_set_flag', 'mail_move',
        'mail_reply', 'mail_send',
        'calendar_find_slot', 'calendar_create_event',
    )

    @api.model
    def _ensure_mail_tools_bound(self):
        """Lägg mail-verktygen i agentens tool_ids och i coworkerns
        auto_allowed_tools (idempotent).

        Varför en hook och inte bara XML: `mail_coworker.xml` är
        `noupdate="1"`, så en REDAN installerad databas uppdaterar aldrig
        de fälten — verktygsposterna skapas men agenten får dem inte, och
        körningen ser dem aldrig. Hooken körs vid varje -u och lägger bara
        till det som saknas; den tar aldrig bort något en användare lagt in.

        `auto_allowed_tools` är en JSON-lista på coworkern. Den läggs till
        med samma lista som är standardregeln — de nya verktygen har
        risk_level=write och släpps av PermissionEngine i AUTO, men en
        stående regel gör dem synliga i granskningen.
        """
        Tool = self.env['ai.tool']
        tools = Tool.search([('name', 'in', list(self.MAIL_TOOLS))])
        if not tools:
            return False
        names = set(tools.mapped('name'))
        missing = set(self.MAIL_TOOLS) - names
        if missing:
            _logger.warning(
                'mail tools not seeded yet: %s', ', '.join(sorted(missing)))

        agent = self.env.ref('user_mail_ai.agent_mail_assistant',
                             raise_if_not_found=False)
        if agent:
            current = set(agent.sudo().tool_ids.ids)
            to_add = [t.id for t in tools if t.id not in current]
            if to_add:
                agent.sudo().write({'tool_ids': [(4, tid) for tid in to_add]})

        coworker = self.env.ref('user_mail_ai.coworker_mail_assistant',
                                raise_if_not_found=False)
        if coworker:
            allowed, _cmds = coworker._standing_rule_lists()
            current = set(allowed)
            to_add = [n for n in self.MAIL_TOOLS if n not in current]
            if to_add:
                coworker.sudo().write({
                    'auto_allowed_tools': json.dumps(
                        allowed + to_add, ensure_ascii=False),
                })
        return True

    # ── Prompt-körningen (mail-ai-prompt D1/D3) ──────────────────────

    def run_prompt(self, prompt='', folder='INBOX', uids=None,
                   session_id=0, history=None):
        """En runda av prompt-dialogen.

        Tillståndslös mellan rundorna annat än sessionen: dialogen håller
        historiken och skickar tillbaka den, sessionen bär kostnadsraden.

        Signerad AUTO (D3): prompten är användarens mandat. Utan signatur
        (ingen `ai_agent_core.api_secret` konfigurerad) gäller normal grind
        — körningen nekar då hellre än auto-godkänner.
        """
        prompt = (prompt or '').strip()
        if not prompt:
            return {'error': 'Prompten är tom.', 'session_id': 0,
                    'reply': '', 'uids': []}

        uids = [int(u) for u in (uids or [])][:MAX_MAIL_PROMPT_UIDS]
        if not uids:
            return {'error': 'Inget mail i urvalet.', 'session_id': 0,
                    'reply': '', 'uids': []}

        coworker = self._prompt_assistant()
        if not coworker:
            return {'error': 'Ingen mail-assistent är konfigurerad.',
                    'session_id': 0, 'reply': '', 'uids': []}

        session = self._prompt_session(coworker, session_id, prompt)
        system_prompt = self._prompt_system_prompt(coworker, folder, uids)

        try:
            from odoo.addons.ai_agent_core.core.provider import Message, Role
        except ImportError:
            return {'error': 'ai_agent_core saknas.', 'session_id': session.id,
                    'reply': '', 'uids': uids}

        messages = self._prompt_messages(history or [], Message, Role)
        signed = coworker.with_context(**coworker._sign_auto_approve(session))
        try:
            response = signed.run_with_history(
                prompt=prompt,
                system_prompt=system_prompt,
                history=messages,
                session=session,
            )
        except Exception as e:  # noqa: BLE001 — rutten svarar med felet
            _logger.exception('mail-ai-prompt failed (uid=%s)', self.env.uid)
            return {'error': 'Körningen misslyckades: %s' % e,
                    'session_id': session.id, 'reply': '', 'uids': uids}

        reply = getattr(response, 'text', None) or str(response or '')
        return {
            'session_id': session.id,
            'reply': reply,
            'uids': uids,
            'error': '',
        }

    def _prompt_assistant(self):
        """Användarens hjälpreda eller default Mail-hjälpredan."""
        user = self.env.user
        if user.ai_coworker_id:
            return user.ai_coworker_id
        default = self.env.ref(
            'user_mail_ai.coworker_mail_assistant', raise_if_not_found=False)
        if default:
            return default
        return self.env['ai.coworker'].search(
            [('name', 'ilike', 'Mail-hjälpredan')], limit=1)

    def _prompt_session(self, coworker, session_id, prompt):
        """Återanvänd sessionen eller skapa en ny för den här användaren.

        `_find_or_create_coworker_session` knyter sessionen till
        (coworker, user) och hanterar idle-fallbacken — en rad som skapas
        direkt tappar den kopplingen.
        """
        sess, _created = (
            self.env['ai.coworker.session']._find_or_create_coworker_session(
                coworker.id, self.env.user.id,
                session_id=int(session_id or 0),
                prompt=prompt,
                machine='Odoo'))
        return sess

    def _prompt_rows(self, folder, uids):
        """Korta rader (ämne/avsändare) för de valda UID:na.

        Batchad header-FETCH ur `user.mail.imap` — samma maskin som listvyn
        använder. Kroppen hämtas INTE här (design D5): 80 kroppar spränger
        kontextfönstret, och `mail_read_body` finns för det.
        """
        imap = self.env['user.mail.imap']
        from odoo.addons.user_mail_imap.models.imap_server import (
            _safe_logout, _select_folder)
        conn = imap._connect_imap()
        try:
            _select_folder(conn, folder)
            return imap._fetch_headers_for_uids(conn, [int(u) for u in uids])
        except Exception as e:  # noqa: BLE001 — raderna är en förhandsvisning
            _logger.warning(
                'prompt rows failed for %r (%d uids): %s: %s',
                folder, len(uids), type(e).__name__, e)
            return []
        finally:
            _safe_logout(conn)

    def _prompt_system_prompt(self, coworker, folder, uids):
        """Instruktionen: urvalet och vad verktygen gör."""
        base = coworker.description or ''
        rows = self._prompt_rows(folder, uids)
        by_uid = {r.get('uid'): r for r in rows}
        lines = []
        for uid in uids:
            row = by_uid.get(uid)
            if not row:
                lines.append('- uid %s (kunde inte läsas)' % uid)
                continue
            lines.append('- uid %s: %s — %s' % (
                uid, row.get('subject') or '(inget ämne)',
                row.get('from_') or ''))
        return (
            base
            + '\n\n## Urval\n'
            + 'Mappen %s, %d mail. UID:na är adresser i användarens egen '
              'brevlåda.\n' % (folder, len(uids))
            + '\n'.join(lines)
            + '\n\n## Så arbetar du\n'
            + '1. Läs mailet med mail_read_body innan du ändrar något.\n'
            + '2. Använd mail_set_flag, mail_move, mail_reply, mail_send, '
              'calendar_find_slot och calendar_create_event.\n'
            + '3. mail_reply defaultar till UTKAST (send=false). Skicka bara '
              'när instruktionen säger det.\n'
            + '4. En kalenderbokning skickar inbjudan automatiskt när '
              'starttiden är i framtiden.\n'
            + '5. Fråga användaren om något är oklart — dialogen kan svara.'
        )

    @staticmethod
    def _prompt_messages(history, Message, Role):
        """Dialoghistoriken → core.Message-lista."""
        role_map = {
            'user': Role.USER,
            'assistant': Role.ASSISTANT,
            'system': Role.SYSTEM,
        }
        out = []
        for item in history or []:
            role = role_map.get((item or {}).get('role'))
            if not role:
                continue
            out.append(Message(role=role,
                               content=(item.get('content') or '')))
        return out
