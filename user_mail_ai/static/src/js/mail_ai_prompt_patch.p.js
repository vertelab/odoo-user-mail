/** @odoo-module **/
import { patch } from "@web/core/utils/patch";
import { MailList } from "@user_mail_imap/components/mail_list/mail_list.esm.js";
import { MailDetail } from "@user_mail_imap/components/mail_detail/mail_detail.esm.js";
import { MailAiPromptDialog } from "../components/mail_ai_prompt_dialog/mail_ai_prompt_dialog.esm.js";

/**
 * AI-knapparna i mailklienten (mail-ai-prompt).
 *
 * Knapparna injiceras med `t-inherit` (extension) från den här modulen, så
 * basmodulen `user_mail_imap` varken känner till AI eller behöver en
 * if-sats. Metoderna läggs på komponentprototyperna med `patch()` — samma
 * mönster som `ai_record_context_patch.js` i ai_agent_core.
 *
 * Urvalet är DET SOM SYNS:
 *   - listan: `props.messages` (vyns rader, redan filtrerade av
 *     flaggfilter/olästfilter/sökning), tak 80.
 *   - meddelandevyn: `props.message` — exakt ett mail.
 *
 * Ingen konvertering av UID:n till något annat sker här: servern slår upp
 * raderna i användarens egen brevlåda.
 */

/** Taket — samma siffra som serverns MAX_UIDS. */
export const MAX_AI_PROMPT_UIDS = 80;

function _openDialog(env, params) {
    // `dialog` är en tjänst i env.services; useService kräver setup(), och
    // patchade metoder körs utanför den. Samma tjänst, samma livstid.
    env.services.dialog.add(MailAiPromptDialog, params);
}

patch(MailList.prototype, {
    /**
     * AI-knappen i listhuvudet: det synliga urvalet, högst 80 mail.
     */
    openAiPrompt() {
        const messages = this.props.messages || [];
        const uids = messages
            .map((m) => m.uid)
            .filter((u) => u !== undefined && u !== null)
            .slice(0, MAX_AI_PROMPT_UIDS);
        if (!uids.length) {
            return;
        }
        _openDialog(this.env, {
            folder: this.props.currentFolder || "INBOX",
            uids,
        });
    },
});

patch(MailDetail.prototype, {
    /**
     * AI-knappen i meddelandevyn: exakt det öppna mailet.
     */
    openAiPrompt() {
        const msg = this.props.message;
        if (!msg || msg.uid === undefined || msg.uid === null) {
            return;
        }
        _openDialog(this.env, {
            folder: this.props.folder || "INBOX",
            uids: [msg.uid],
            subject: msg.subject || "",
        });
    },
});
