# -*- coding: utf-8 -*-
"""Prompt-dialogen i mailklienten (mail-ai-prompt).

Rutten är TILLSTÅNDSLÖS mellan rundorna annat än sessionen på
`ai.coworker.session` (design D1). Varje runda är ett anrop — ingen pausad
loop, ingen SSE, ingen väntande tråd. Dialogen håller historiken och
skickar tillbaka den; servern äger sessionen och kostnadsraden.

Körningen är signerad AUTO (`_sign_auto_approve`): prompten är användarens
mandat, och en obevakad körning ska inte skapa `ai.coworker.hitl`-poster
som ingen tittar på.
"""

from odoo import http
from odoo.http import request


class MailAiPromptController(http.Controller):

    @http.route('/imap/ai/prompt', type='json', auth='user')
    def prompt(self, prompt='', folder='INBOX', uids=None, session_id=0,
               history=None):
        """En runda: skicka en instruktion till mail-AI:n.

        Tunn rutt — allt arbete ligger i modellen (testbart utan request).

        Args:
            prompt: användarens instruktion (eller fritextsvaret på en
                kontrollfråga).
            folder: mappen UID:na hör till.
            uids: det SYNLIGA urvalet — de rader listan visar (högst 80).
            session_id: 0 = skapa ny session; annars fortsätt samma.
            history: [{role, content}] — dialogens turer så här långt.

        Returns:
            {'session_id': int, 'reply': str, 'uids': [int], 'error': str|''}
        """
        return request.env['user_mail_ai.mail.tools'].run_prompt(
            prompt=prompt, folder=folder, uids=uids,
            session_id=session_id, history=history)
