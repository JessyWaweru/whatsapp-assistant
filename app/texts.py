"""Customer-facing fixed messages, one language at a time.

Each customer gets either English or casual Kenyan Swahili/Sheng, never both glued together.
The language is remembered per phone (Conversation.language) and updated from what they write.
Edit wording here; keep the typed commands (YES/NDIO, CANCEL, RETRY, PAID/NIMELIPA) recognisable.
"""

import re

EN, SW = "en", "sw"

# Everyday Swahili/Sheng words that almost never appear in English messages.
SWAHILI_WORDS = {
    "nataka", "ninataka", "nitaka", "naomba", "niaje", "mambo", "sasa", "habari", "bei", "ngapi", "ni", "na",
    "ya", "kwa", "hii", "hiyo", "hizo", "hizi", "iko", "ziko", "uko", "mko", "kitu", "gani", "nini", "sawa",
    "poa", "fiti", "asante", "asanti", "tafadhali", "ndio", "ndiyo", "hapana", "sitaki", "moja", "mbili",
    "tatu", "nne", "tano", "lipa", "kulipa", "nimelipa", "nimeshalipa", "pesa", "mtu", "niletee", "naeza",
    "naweza", "unaweza", "inauma", "kulala", "usingizi", "tumbo", "kichwa", "simu", "namba", "leo", "kesho",
    "wapi", "aje", "vipi", "sana", "mzigo", "bado", "ama", "au", "je", "yangu", "yako", "msee", "tuma",
    "ghairi", "jaribu", "tena", "nitumie", "nikuletee", "ile", "hio", "zile", "kuna", "hakuna", "nko",
}


def guess_language(text: str) -> str | None:
    """SW if the message has Swahili/Sheng words, None if it gives no signal (e.g. "1", "yes", "ok")."""
    words = set(re.findall(r"[a-z']+", text.lower()))
    if words & SWAHILI_WORDS:
        return SW
    if len(words) >= 3:  # a real sentence with no Swahili in it
        return EN
    return None


T: dict[str, dict[str, str]] = {
    # delivery
    "delivery_q": {EN: "🚚 *How would you like to get it?*", SW: "🚚 *Utapataje order yako?*"},
    "far_note": {EN: " (far areas may need a top-up; the team will confirm)",
                 SW: " (kwa sehemu za mbali bei inaweza ongezeka kidogo, team itaconfirm)"},
    "far_short": {EN: " · far areas may need a top-up", SW: " · mbali bei inaweza ongezeka"},
    "list_button": {EN: "Choose delivery", SW: "Chagua delivery"},
    "list_footer": {EN: "Or type the number, e.g. 1", SW: "Ama andika namba, e.g. 1"},
    "list_fallback": {EN: "Reply with the number.", SW: "Jibu na namba."},
    # reminders when the customer asks something mid-order
    "rem_delivery": {EN: "Your order is waiting: reply with the delivery number, or CANCEL.",
                     SW: "Order yako bado iko: jibu na namba ya delivery, ama CANCEL."},
    "rem_confirm": {EN: "Your order is waiting: reply YES to pay with M-Pesa, or CANCEL.",
                    SW: "Order yako bado iko: jibu NDIO ulipe na M-Pesa, ama CANCEL."},
    "rem_phone": {EN: "Your order is waiting: send the M-Pesa number to charge (07XX or 01XX), or CANCEL.",
                  SW: "Order yako bado iko: tuma namba ya M-Pesa (07XX ama 01XX), ama CANCEL."},
    "rem_failed": {EN: "Reply RETRY to resend the M-Pesa prompt, or CANCEL.",
                   SW: "Jibu RETRY nikutumie prompt ya M-Pesa tena, ama CANCEL."},
    "rem_waiting": {EN: "Once you've approved the M-Pesa prompt, reply PAID and I'll confirm.",
                    SW: "Ukimaliza kulipa, jibu NIMELIPA nicheki."},
    # ordering
    "old_button": {EN: "That button is from an older order (#{id}). Tell me what you'd like to order and we'll start fresh.",
                   SW: "Hiyo button ni ya order ya zamani (#{id}). Niambie unataka nini tuanze order mpya."},
    "order_waiting": {EN: "You already have order #{id} waiting for payment.",
                      SW: "Uko na order #{id} bado inangoja malipo."},
    "not_found": {EN: "I couldn't find \"{name}\" in our list.", SW: "Sijapata \"{name}\" kwa list yetu."},
    "out_of_stock": {EN: "{name} is out of stock right now.", SW: "{name} imeisha kwa stock saa hii."},
    "qty": {EN: "For {name} I can take 1 to {max} here.", SW: "{name} naweza chukua 1 hadi {max} hapa."},
    "ask_product": {EN: "Which product would you like, and how many?", SW: "Ungependa product gani, na ngapi?"},
    "confirm": {EN: "Ready? Pay with M-Pesa below.", SW: "Uko ready? Lipa na M-Pesa hapa chini."},
    "btn_pay": {EN: "💳 Pay with M-Pesa", SW: "💳 Lipa na M-Pesa"},
    "btn_cancel": {EN: "❌ Cancel", SW: "❌ Cancel"},
    "confirm_footer": {EN: "Or type YES to pay, CANCEL to stop", SW: "Ama andika NDIO kulipa, CANCEL ku-stop"},
    # M-Pesa number
    "ask_phone_q": {EN: "📱 *Which M-Pesa number should I charge?*", SW: "📱 *Nitume prompt ya M-Pesa kwa namba gani?*"},
    "ask_phone_default": {EN: "Tap below to use *+{phone}*, or type another number (07XX or 01XX).",
                          SW: "Bonyeza hapa chini utumie *+{phone}*, ama andika namba ingine (07XX ama 01XX)."},
    "btn_usenum": {EN: "✅ Use this number", SW: "✅ Tumia namba hii"},
    "usenum_footer": {EN: "Or type YES to use this number", SW: "Ama andika NDIO utumie hii"},
    "ask_phone_none": {EN: "Send a Kenyan number like 0712 345 678.", SW: "Tuma namba ya Kenya, kama 0712 345 678."},
    "bad_number": {EN: "That doesn't look like a Kenyan M-Pesa number. Please send it like 0712 345 678 or "
                       "0112 345 678, or reply CANCEL.",
                   SW: "Hiyo haionekani kama namba ya M-Pesa ya Kenya. Itume hivi: 0712 345 678 ama "
                       "0112 345 678, ama jibu CANCEL."},
    # cancel
    "cancelled": {EN: "Order #{id} is cancelled.{note}", SW: "Order #{id} imecancel.{note}"},
    "cancel_note": {EN: " If an M-Pesa prompt still pops up, just ignore it.", SW: " Prompt ya M-Pesa ikikuja, iignore tu."},
    "nothing_to_cancel": {EN: "There's no open order to cancel. How else can I help?",
                          SW: "Hakuna order ya kucancel. Nikusaidie aje?"},
    # payment
    "check_phone": {EN: "📲 *Check your phone*\n\nAn M-Pesa prompt for *{amount}* is on its way to +{phone}. "
                        "Enter your PIN to pay.",
                    SW: "📲 *Cheki simu yako*\n\nPrompt ya M-Pesa ya *{amount}* inakuja kwa +{phone}. "
                        "Weka PIN yako ulipe."},
    "btn_paid": {EN: "✅ I've paid", SW: "✅ Nimelipa"},
    "paid_footer": {EN: "Or type PAID once done", SW: "Ama andika NIMELIPA ukimaliza"},
    "charge_failed": {EN: "⚠️ Sorry, I couldn't send the M-Pesa prompt.", SW: "⚠️ Pole, prompt ya M-Pesa haijaenda."},
    "btn_retry": {EN: "🔁 Retry", SW: "🔁 Jaribu tena"},
    "retry_footer": {EN: "Or type RETRY or CANCEL", SW: "Ama andika RETRY ama CANCEL"},
    "pay_failed": {EN: "⚠️ The M-Pesa payment didn't go through. Tap Retry to resend the prompt.",
                   SW: "⚠️ Malipo ya M-Pesa hayajapita. Bonyeza Jaribu tena nikutumie prompt tena."},
    "not_yet": {EN: "I haven't received the payment yet. I'll confirm here as soon as it comes in.",
                SW: "Bado sijapata malipo. Nitakuconfirm hapa yakiingia."},
    "still_with_team": {EN: "I've already passed this to the team, and they'll message you shortly. "
                            "Meanwhile I can still help with products and orders.",
                        SW: "Nimeshapeana hii kwa team, watakutumia message soon. Kwa sasa bado naweza "
                            "kukusaidia na products na orders."},
    # order cards and receipt page
    "card_summary": {EN: "Order summary", SW: "Order yako"},
    "card_paid": {EN: "Payment received", SW: "Malipo yamefika"},
    "badge_awaiting": {EN: "Awaiting payment", SW: "Inangoja malipo"},
    "badge_paid": {EN: "Paid", SW: "Imelipwa"},
    "badge_cancelled": {EN: "Cancelled", SW: "Imecancel"},
    "badge_failed": {EN: "Not paid", SW: "Haijalipwa"},
    "more_items": {EN: "+{n} more items", SW: "+{n} products zingine"},
    "delivery": {EN: "Delivery", SW: "Delivery"},
    "total": {EN: "Total", SW: "Total"},
    "view_order": {EN: "View order", SW: "Ona order"},
    "confirm_short": {EN: "*Order #{id}* · Total *{total}*\n\nReady? Pay with M-Pesa below.",
                      SW: "*Order #{id}* · Total *{total}*\n\nUko ready? Lipa na M-Pesa hapa chini."},
    "paid_short": {EN: "✅ Asante! We've received *{total}* for order #{id}.\n\nThe team will contact you to "
                       "arrange delivery. 🙏",
                   SW: "✅ Asante! Tumepokea *{total}* ya order #{id}.\n\nTeam itakucheki mpange delivery. 🙏"},
    "page_mpesa": {EN: "Paid with M-Pesa", SW: "Imelipwa na M-Pesa"},
    "page_questions": {EN: "Questions? Reply in the WhatsApp chat.", SW: "Uko na swali? Jibu kwa WhatsApp chat."},
    "paid": {EN: "✅ *Payment received, thank you!*", SW: "✅ *Malipo yamefika, asante!*"},
    "paid_after": {EN: "The team will contact you to arrange delivery. 🙏", SW: "Team itakucheki mpange delivery. 🙏"},
}


def t(key: str, lang: str, **kw) -> str:
    entry = T[key]
    return entry.get(lang, entry[EN]).format(**kw)
