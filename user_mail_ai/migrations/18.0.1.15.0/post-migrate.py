# -*- coding: utf-8 -*-
"""18.0.1.15.0 — Mail-triage får verktyget `okf_query`.

`ai_agent_core` registrerade `okf_query` (strukturerad OKF-läsning genom
ORM:en) i 18.0.2.0.135. Verktyget kopplas till agenter explicit via
`tool_ids`, och `agent_mail_assistant` har en explicit lista i
`data/mail_coworker.xml`.

Men den filen ligger under `<data noupdate="1">`: XML-raden når bara en
nyinstallation. Den befintliga agenten (ir_model_data
`user_mail_ai.agent_mail_assistant`, noupdate=t) uppdateras aldrig av
xmlid-laddningen — därför tillägget här.

Idempotent: verktyget läggs till med `(4, id)` bara om det saknas. En
agents egna anpassningar rörs inte.
"""

import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    from odoo.api import Environment, SUPERUSER_ID

    env = Environment(cr, SUPERUSER_ID, {})
    tool = env.ref('ai_agent_core.tool_okf_query', raise_if_not_found=False)
    if not tool:
        _logger.warning(
            '18.0.1.15.0: ai_agent_core.tool_okf_query saknas — '
            'ai_agent_core är för gammal, hoppar')
        return
    agent = env.ref(
        'user_mail_ai.agent_mail_assistant', raise_if_not_found=False)
    if not agent:
        _logger.warning(
            '18.0.1.15.0: user_mail_ai.agent_mail_assistant saknas — hoppar')
        return
    if tool in agent.tool_ids:
        _logger.info('18.0.1.15.0: Mail-triage har redan okf_query')
        return
    agent.write({'tool_ids': [(4, tool.id)]})
    _logger.info('18.0.1.15.0: Mail-triage fick okf_query')
