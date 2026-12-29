# User Mail: AI Assistant

Personlig AI-mailhjälpreda — IMAP-triage, Odoo Mind (graf), Teams→kalender.

## Vad som OKF-indexeras

`user_mail_ai.mail` är den modell som driver sökfältet i mailklienten. Den
registrerar sig både för dirty-indexering och som **sökdrivande** modell:
den garanteras en andel av varje indexeringskörning, så en stor bulk-kö
(t.ex. ett arkiv med tiotusentals poster) kan inte svälta ut den.

## `mail.message` indexeras inte längre

`mail.message` var registrerad för dirty-indexering och stod i drift för
**83 959 av 108 378** köade poster — 77,5 % av hela kön — utan att mata
någon användarsynlig sökning. Sökfältet läser `user_mail_ai.mail`, som har
sin egen registrering, och den företagsägda grenen av `mail.message`
producerade noll koncept i drift (alla 40 mail-nycklade koncept är
användarägda).

Modellen behåller `ai.okf.mixin` — fälten finns kvar och historiska rader
rörs inte. Det är bara registreringen som är borttagen:
`_okf_dirty_fields()` returnerar en tom mängd och `_register_hook()` är
borta.

**Konsekvens:** gamla `mail.message`-koncept uppdateras inte längre. Skulle
något framöver behöva dem går de att registrera om — men kontrollera först
att en konsument faktiskt läser dem, annars är det samma fälla igen.

## Mail-hjälpredans meny

Menyvalet skapas inte av modulen. En `<record>` utan `name` kraschade
registerladdningen i en färsk databas (`NOT NULL` på `ir_ui_menu.name`) —
i drift överlevde raden, så kraschen var osynlig där.

## AI-knapparna i mailklienten

Två knappar, en dialog — `MailAiPromptDialog` (`/imap/ai/prompt`):

| Var | Urval |
|---|---|
| Listhuvudet, efter **Regel** | Det **synliga** urvalet: raderna vyn visar, filtrerade av flaggfilter, olästfilter och sökning. Tak **80**. |
| Meddelandevyn, efter **Regel** | Exakt det **öppna** mailet (1). |

Knapparna injiceras med `t-inherit` (extension) från den här modulen
(`static/src/xml/mail_ai_buttons.xml`) och metoderna läggs på
komponentprototyperna med `patch()` (`static/src/js/mail_ai_prompt_patch.js`).
Basmodulen `user_mail_imap` känner inte till AI — den går att avinstallera
utan att klienten slutar fungera.

### Dialogen är flerrundig utan pausad loop

En runda = ett anrop. Servern är tillståndslös mellan rundorna annat än
sessionen (`ai.coworker.session`); dialogen håller historiken och skickar
tillbaka den. Varje runda är ett fullt `run_with_history`-anrop.

Skälet är att en pausad loop kräver en väntande tråd och en SSE-anslutning
per dialog. En runda = ett anrop tål omladdning och visar frågan direkt.

**Ett mail i taget.** Urvalet är en kö (design D5): en körning över 80
mailkroppar spränger kontextfönstret, och felorsaken blir omöjlig att
spåra. Varje mail får en rad i utfallslistan; "Avbryt" stoppar mellan
mailen. Kropparna skickas inte i prompten — AI:n hämtar dem med
`mail_read_body`.

### Signerad AUTO — prompten är mandatet

Rutten kör `coworker.with_context(**coworker._sign_auto_approve(session))`.
Utan signaturen (ingen `ai_agent_core.api_secret` konfigurerad) gäller
normal grind. Inga `ai.coworker.hitl`-poster skapas — en obevakad körning
ska inte lämna frågor till en människa som inte sitter där.

### Verktygsytan (`user_mail_ai.mail.tools`)

Egna `ai.tool`-poster, inte `odoo_call_method`: `PermissionEngine` stoppar
`odoo_call_method`/`odoo_unlink` **hårt** i AUTO. Verktygen har
`risk_level` = `read_only` eller `write` — aldrig `destructive`.

| Verktyg | Vad det gör |
|---|---|
| `mail_read_body(folder, uid)` | Ämne, avsändare, datum, flaggor och **kroppen som text** |
| `mail_set_flag(folder, uid, flag, value)` | Sätter en av de sex etiketterna |
| `mail_move(folder, uid, to_folder)` | Flyttar (rensar båda mapparnas cache) |
| `mail_reply(folder, uid, body, send=False)` | Svarar i tråden — **utkast** som default |
| `mail_send(to, subject, body)` | Skickar ett nytt mail |
| `calendar_find_slot(attendees, duration_minutes, after)` | Lediga fönster (mån–fre 08–17) utan krock |
| `calendar_create_event(...)` | Skapar händelsen; **inbjudan går ut** om inte `no_mail_to_attendees` |

⚠ `no_mail_to_attendees` är en **context**-nyckel i kalendern, inte ett
fält (`calendar_attendee.py`). Att lägga den i `vals` kraschar med
`ValueError: Invalid field`.
