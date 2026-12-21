"""Inline-button admin menu shared across the 7 personal Telegram bots.

Usage in bot.py:

    from tg_admin import AdminMenu
    ADMIN = AdminMenu(
        auth         = AUTH,
        send         = send_message,
        edit         = edit_message,
        answer_cb    = answer_callback,
        resolve_name = resolve_chat_name,   # optional
        restart_fn   = _trigger_self_restart,  # optional → «🔄 Перезапустить бота»
    )
    ADMIN.show_reboot = True   # host owner only → «🔄 Перезагрузить Windows» (winrb:ask)
    ADMIN.show_update = True   # CLI owner only  → «⬆️ Обновить CLI» (cliupd:ask)

    # in handle_message:
    if text == "/admin":
        ADMIN.show_main(chat_id, from_id=msg["from"]["id"])
        return

    # in handle_callback, BEFORE answering the callback yourself:
    if ADMIN.handle_callback(chat_id, msg_id, data, cb_id,
                             from_id=cb["from"]["id"]):
        return

The owner gate runs on ``from_id`` (the actual sender) when given, else on
``chat_id`` (fine in private chats, where they are equal). Do NOT put GROUP
ids into a bot's ENV-whitelist: in a whitelisted group a chat_id-only gate
would hand the menu to every member — pass from_id at the call sites instead.

The optional buttons (restart / reboot / update) are rendered here but their
non-adm callbacks (winrb:ask, cliupd:ask) are handled by the owning bot's own
dispatcher — this module only renders them. adm:restart IS handled here.
"""
from __future__ import annotations

import html
import logging

log = logging.getLogger("tg-admin")


def _kb_back() -> dict:
    return {"inline_keyboard": [
        [{"text": "🔙 Назад", "callback_data": "adm:main"},
         {"text": "❌ Закрыть", "callback_data": "adm:close"}],
    ]}


class AdminMenu:
    def __init__(self, *, auth, send, edit, answer_cb, resolve_name=None,
                 restart_fn=None):
        """
        auth         — TgAuth instance
        send         — send_message(chat_id, text, reply_markup=None)
        edit         — edit_message(chat_id, msg_id, text, reply_markup=None)
        answer_cb    — answer_callback(cb_id, text="")
        resolve_name — optional callable(int) -> str  (chat display name)
        restart_fn   — optional callable(chat_id) -> bool | None. If given, the menu
                       shows a «🔄 Перезапустить бота» button with a confirm
                       step; on confirm restart_fn(chat_id) is invoked.
                       A raised exception or an explicit False means "the
                       restart was not started" and is reported to the
                       owner; None and any other answer mean "accepted".
        """
        self.auth         = auth
        self.send         = send
        self.edit         = edit
        self.answer_cb    = answer_cb
        self.resolve_name = resolve_name
        self.restart_fn   = restart_fn
        # Optional «🔄 Перезагрузить Windows» button. Set True by the bot that
        # owns the host. Callback winrb:ask is handled by that bot,
        # NOT here — this module only renders the button.
        self.show_reboot  = False
        # Optional «⬆️ Обновить CLI» button. Set True by the bot that owns the
        # CLI binary. Callback cliupd:ask is handled by that bot's dispatcher
        # (not here — this module only renders the button).
        self.show_update  = False

    # ---------- keyboards ----------

    def _kb_main(self) -> dict:
        rows = [
            [{"text": "👥 Кто подключён", "callback_data": "adm:users"},
             {"text": "🚫 Отозвать гостя", "callback_data": "adm:revoke"}],
        ]
        if self.restart_fn:
            rows.append([{"text": "🔄 Перезапустить бота",
                          "callback_data": "adm:restart"}])
        if self.show_reboot:
            rows.append([{"text": "🔄 Перезагрузить Windows",
                          "callback_data": "winrb:ask"}])
        if self.show_update:
            rows.append([{"text": "⬆️ Обновить CLI",
                          "callback_data": "cliupd:ask"}])
        rows.append([{"text": "❌ Закрыть", "callback_data": "adm:close"}])
        return {"inline_keyboard": rows}

    # ---------- helpers ----------

    def _name(self, cid: int) -> str:
        if not self.resolve_name:
            return ""
        try:
            return self.resolve_name(cid) or ""
        except Exception:
            log.exception("resolve_name failed for %s", cid)
            return ""

    def _fmt(self, cid: int) -> str:
        n = self._name(cid)
        if n:
            return f"<code>{cid}</code> — {html.escape(n)}"
        return f"<code>{cid}</code>"

    def _main_text(self) -> str:
        env_n = len(self.auth.env_whitelist)
        dyn_n = len(self.auth.list_dynamic())
        return ("<b>🔧 Меню владельца</b>\n\n"
                f"ENV-whitelist (постоянные): <b>{env_n}</b>\n"
                f"Через /auth (можно отозвать): <b>{dyn_n}</b>")

    # ---------- entry points ----------

    def show_main(self, chat_id: int, *, from_id: int | None = None) -> None:
        """Render the main menu. ``from_id`` (the sender's user id) is the gated
        principal when given; None falls back to ``chat_id`` (pre-from_id
        behavior, safe only in private chats)."""
        actor = chat_id if from_id is None else from_id
        if not self.auth.is_env(actor):
            self.send(chat_id,
                      "⛔ /admin доступен только владельцу бота (ENV-whitelist).")
            return
        self.send(chat_id, self._main_text(), reply_markup=self._kb_main())

    def handle_callback(self, chat_id: int, msg_id: int,
                        data: str, cb_id: str, *,
                        from_id: int | None = None) -> bool:
        """Handle adm:* callbacks. Returns True if it consumed the callback.
        ``from_id`` (cb["from"]["id"]) is the gated principal when given; None
        falls back to ``chat_id`` (safe only in private chats)."""
        if not data.startswith("adm:"):
            return False

        actor = chat_id if from_id is None else from_id
        if not self.auth.is_env(actor):
            try: self.answer_cb(cb_id, "⛔ Только владельцу")
            except Exception: pass
            return True

        try: self.answer_cb(cb_id)
        except Exception: pass

        action = data[len("adm:"):]

        if action == "main":
            self.edit(chat_id, msg_id, self._main_text(), reply_markup=self._kb_main())
        elif action == "close":
            self.edit(chat_id, msg_id, "Меню закрыто.")
        elif action == "users":
            self._show_users(chat_id, msg_id)
        elif action == "revoke":
            self._show_revoke_list(chat_id, msg_id)
        elif action.startswith("rev:"):
            try:    target = int(action[len("rev:"):])
            except ValueError: return True
            self._show_revoke_confirm(chat_id, msg_id, target)
        elif action.startswith("do:"):
            try:    target = int(action[len("do:"):])
            except ValueError: return True
            self._do_revoke(chat_id, msg_id, target)
        elif action == "restart":
            self._show_restart_confirm(chat_id, msg_id)
        elif action == "restart_yes":
            self._do_restart(chat_id, msg_id)
        else:
            log.warning("unknown admin action: %r", action)

        return True

    def _show_restart_confirm(self, chat_id: int, msg_id: int) -> None:
        if not self.restart_fn:
            return
        text = ("🔄 <b>Перезапустить бота?</b>\n\n"
                "Текущие незавершённые операции прервутся. "
                "<i>Бот вернётся через ~15 сек.</i>")
        kb = {"inline_keyboard": [
            [{"text": "✅ Да, перезапустить", "callback_data": "adm:restart_yes"},
             {"text": "🔙 Нет",               "callback_data": "adm:main"}],
        ]}
        self.edit(chat_id, msg_id, text, reply_markup=kb)

    def _do_restart(self, chat_id: int, msg_id: int) -> None:
        if not self.restart_fn:
            return
        self.edit(chat_id, msg_id,
                  "🔄 <b>Перезапускаюсь…</b>\nВернусь через ~15 сек.")
        try:
            refused = self.restart_fn(chat_id) is False
            if refused:
                log.warning("restart_fn answered False: the restart was not started")
        except Exception:
            log.exception("restart_fn failed")
            refused = True
        if refused:
            self.send(chat_id, "❌ Не смог запустить перезапуск — см. лог.")

    # ---------- screens ----------

    def _show_users(self, chat_id: int, msg_id: int) -> None:
        lines = ["<b>👥 Подключённые к боту</b>", ""]
        env = sorted(self.auth.env_whitelist)
        lines.append("<b>ENV-whitelist (постоянные):</b>")
        if env:
            lines.extend(f"• {self._fmt(cid)}" for cid in env)
        else:
            lines.append("• <i>(пусто)</i>")
        lines.append("")
        lines.append("<b>Через /auth (можно отозвать):</b>")
        dyn = self.auth.list_dynamic()
        if dyn:
            lines.extend(f"• {self._fmt(cid)}" for cid in dyn)
        else:
            lines.append("• <i>(никого)</i>")
        self.edit(chat_id, msg_id, "\n".join(lines), reply_markup=_kb_back())

    def _show_revoke_list(self, chat_id: int, msg_id: int) -> None:
        dyn = self.auth.list_dynamic()
        if not dyn:
            self.edit(chat_id, msg_id,
                      "<b>🚫 Отзыв гостей</b>\n\nЧерез /auth никто не авторизован.",
                      reply_markup=_kb_back())
            return
        rows = []
        for cid in dyn:
            label_name = self._name(cid)
            label = "🚫 " + (label_name if label_name else str(cid))
            if len(label) > 38:
                label = label[:37] + "…"
            rows.append([{"text": label, "callback_data": f"adm:rev:{cid}"}])
        rows.append([{"text": "🔙 Назад",   "callback_data": "adm:main"},
                     {"text": "❌ Закрыть", "callback_data": "adm:close"}])
        self.edit(chat_id, msg_id,
                  "<b>🚫 Кого отозвать?</b>\n\nТык по гостю — будет запрос подтверждения.",
                  reply_markup={"inline_keyboard": rows})

    def _show_revoke_confirm(self, chat_id: int, msg_id: int, target: int) -> None:
        if target in self.auth.env_whitelist:
            self.edit(chat_id, msg_id,
                      f"⛔ {self._fmt(target)} в ENV-whitelist — отозвать "
                      "можно только через env var.",
                      reply_markup=_kb_back())
            return
        if target not in set(self.auth.list_dynamic()):
            self.edit(chat_id, msg_id,
                      f"❌ {self._fmt(target)} уже не в /auth-списке.",
                      reply_markup=_kb_back())
            return
        text = (f"<b>Отозвать?</b>\n\n{self._fmt(target)}\n\n"
                "После отзыва гость снова станет посторонним. "
                "Чтобы вернуть — должен будет заново выполнить "
                "<code>/auth &lt;код&gt;</code>.")
        kb = {"inline_keyboard": [
            [{"text": "✅ Да, отозвать",   "callback_data": f"adm:do:{target}"},
             {"text": "🔙 Нет",            "callback_data": "adm:revoke"}],
        ]}
        self.edit(chat_id, msg_id, text, reply_markup=kb)

    def _do_revoke(self, chat_id: int, msg_id: int, target: int) -> None:
        if target in self.auth.env_whitelist:
            self.edit(chat_id, msg_id,
                      f"⛔ {self._fmt(target)} в ENV-whitelist — отозвать "
                      "можно только через env var.",
                      reply_markup=_kb_back())
            return
        ok = self.auth.revoke(target)
        if ok:
            text = (f"✅ Отозван {self._fmt(target)}."
                    + getattr(self.auth, "last_revoke_note", ""))
        else:
            text = f"❌ <code>{target}</code> не найден в /auth-списке."
        self.edit(chat_id, msg_id, text, reply_markup=_kb_back())
