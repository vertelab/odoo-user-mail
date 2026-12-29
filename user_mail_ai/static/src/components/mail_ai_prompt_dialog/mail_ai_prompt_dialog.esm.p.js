/** @odoo-module **/
import { Component, useState } from "@odoo/owl";
import { Dialog } from "@web/core/dialog/dialog";
import { rpc } from "@web/core/network/rpc";

/**
 * Prompt-dialogen för mail-AI:n (mail-ai-prompt).
 *
 * En och samma dialog för båda knapparna: listhuvudets (det synliga
 * urvalet, högst 80) och meddelandevyns (ett mail). Vad som skiljer är
 * `uids` och `folder` som anroparen skickar in.
 *
 * FLERRUNDIG UTAN PAUSAD LOOP (design D1): varje runda är ett
 * `rpc("/imap/ai/prompt")`-anrop. Servern är tillståndslös mellan rundorna
 * annat än sessionen; dialogen håller historiken.
 *
 * ETT MAIL I TAGET (design D5): urvalet är en KÖ. Varje mail får sin egen
 * session och sin egen rad i utfallslistan. Skälet är kostnaden: en
 * körning över 80 mailkroppar spränger kontextfönstret och gör en felorsak
 * omöjlig att spåra — per mail blir varje rad läsbar och avbrytbar.
 */
export class MailAiPromptDialog extends Component {
    static template = "user_mail_ai.MailAiPromptDialog";
    static components = { Dialog };
    static props = {
        // `close` injiceras av dialogService, inte av anroparen.
        close: { type: Function, optional: true },
        folder: { type: String, optional: true },
        uids: { type: Array, optional: true },
        subject: { type: String, optional: true },
    };

    setup() {
        this.state = useState({
            prompt: "",
            answer: "",
            reply: "",
            sessionId: 0,
            history: [],
            running: false,
            error: null,
            rounds: 0,
            // Kön: uid:n kvar att köra, och raden per mail med utfall.
            queue: this._uids(),
            currentIndex: 0,
            results: [],
            cancelled: false,
        });
    }

    _uids() {
        return (this.props.uids || [])
            .map((u) => parseInt(u, 10))
            .filter((u) => !Number.isNaN(u));
    }

    get uids() {
        return this._uids();
    }

    get mailCount() {
        return this.uids.length;
    }

    /** Är urvalet ett enda mail (meddelandevyns väg)? */
    get isSingle() {
        return this.mailCount === 1;
    }

    /** Aktuellt mail (null när kön är slut). */
    get currentUid() {
        return this.state.queue[this.state.currentIndex] ?? null;
    }

    get hasMore() {
        return this.currentUid !== null;
    }

    get canSend() {
        return (
            !this.state.running
            && this.hasMore
            && this.mailCount > 0
            && this.state.prompt.trim().length > 0
        );
    }

    get canAnswer() {
        return (
            !this.state.running
            && this.hasMore
            && this.state.sessionId > 0
            && this.state.answer.trim().length > 0
        );
    }

    get finished() {
        return !this.hasMore && this.state.results.length > 0;
    }

    async onSend() {
        if (!this.canSend) {
            return;
        }
        const text = this.state.prompt.trim();
        await this._run(text, this.currentUid);
    }

    /**
     * Nästa mail i kön.
     *
     * Dialogen fortsätter inte automatiskt: användaren ser resultatet för
     * mailet innan nästa börjar, så en fråga på mail 1 kan besvaras innan
     * mail 2 körs.
     */
    next() {
        if (!this.hasMore) {
            return;
        }
        this.state.answer = "";
        this.state.reply = "";
        this.state.history = [];
        this.state.sessionId = 0;
        this.state.currentIndex += 1;
    }

    /** Avbryt: resten av kön körs inte (design D5). */
    cancel() {
        this.state.cancelled = true;
        this.state.queue = this.state.queue.slice(0, this.state.currentIndex);
    }

    async onAnswer() {
        if (!this.canAnswer) {
            return;
        }
        const text = this.state.answer.trim();
        this.state.answer = "";
        await this._run(text, this.currentUid);
    }

    /**
     * En runda: skicka texten till servern tillsammans med historiken.
     *
     * Historiken byggs här (inte på servern) eftersom det är dialogen som
     * äger turen. Servern sparar sessionen och kostnadsraden.
     */
    async _run(text, uid) {
        if (uid === null || uid === undefined) {
            return;
        }
        this.state.running = true;
        this.state.error = null;
        try {
            const result = await rpc("/imap/ai/prompt", {
                prompt: text,
                folder: this.props.folder || "INBOX",
                uids: [uid],
                session_id: this.state.sessionId || 0,
                history: this.state.history,
            });
            if (result.error) {
                this.state.error = result.error;
                this._recordResult(uid, result.error, true);
                return;
            }
            this.state.history = [
                ...this.state.history,
                { role: "user", content: text },
                { role: "assistant", content: result.reply || "" },
            ];
            this.state.sessionId = result.session_id || this.state.sessionId;
            this.state.reply = result.reply || "";
            this.state.rounds += 1;
            this._recordResult(uid, result.reply || "");
        } catch (e) {
            this.state.error = e.message || String(e);
            this._recordResult(uid, this.state.error, true);
        } finally {
            this.state.running = false;
        }
    }

    /** En rad per mail i utfallslistan — uppdatera i stället för dubblett. */
    _recordResult(uid, text, isError = false) {
        const found = this.state.results.find((r) => r.uid === uid);
        if (found) {
            found.text = text;
            found.isError = isError;
        } else {
            this.state.results.push({ uid, text, isError });
        }
    }
}
