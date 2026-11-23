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
    # website chat (app/web.py)
    "web_greeting": {EN: "Hi! I'm {shop}'s assistant. Ask me about products, prices or delivery.",
                     SW: "Niaje! Mimi ni assistant wa {shop}. Niulize kuhusu products, bei ama delivery."},
    # No links in the text: the widget shows the wa.me link as a "Continue on WhatsApp" button.
    "web_handoff": {EN: "A person from the team can help with this. Tap Continue on WhatsApp below to chat with them.",
                    SW: "Mtu wa team atakusaidia na hii. Bonyeza Continue on WhatsApp hapa chini uongee nao."},
    "web_unsure_link": {EN: "You can also chat with the team: tap Continue on WhatsApp below.",
                        SW: "Unaweza pia ongea na team: bonyeza Continue on WhatsApp hapa chini."},
    "web_handoff_prefill": {EN: "Hi {shop}, I was chatting with the assistant on your website and need a person to help.",
                            SW: "Niaje {shop}, nilikuwa nachat na assistant kwa website yenu na nahitaji mtu anisaidie."},
    "web_order_title": {EN: "Your order summary:", SW: "Summary ya order yako:"},
    "web_items_total": {EN: "Items total: KES {total:,}", SW: "Jumla ya products: KES {total:,}"},
    "web_order_demo": {EN: "This is a demo, so no payment is taken. In the live version this sends an M-Pesa prompt to your phone.",
                       SW: "Hii ni demo, kwa hivyo hakuna malipo. Kwa version ya live, hii inatuma M-Pesa prompt kwa simu yako."},
    "web_order_live": {EN: "Tap Continue on WhatsApp to send this to the team and finish your order there.",
                       SW: "Bonyeza Continue on WhatsApp utume hii kwa team na umalizie order yako huko."},
    "web_order_prefill": {EN: "Hi {shop}, I'd like to order (from your website chat):",
                          SW: "Niaje {shop}, nataka ku-order (kutoka website chat):"},
    "web_rate_limited": {EN: "You've sent a lot of messages in a short time. Please wait a few minutes and try again.",
                         SW: "Umetuma messages nyingi kwa muda mfupi. Tafadhali ngoja dakika chache ujaribu tena."},
    # delivery
    "delivery_q": {EN: "🚚 *How would you like to get it?*", SW: "🚚 *Utapataje order yako?*"},
    "far_note": {EN: " (far areas may need a top-up; the team will confirm)",
                 SW: " (kwa sehemu za mbali bei inaweza ongezeka kidogo, team itaconfirm)"},
    "far_short": {EN: " · far areas may need a top-up", SW: " · mbali bei inaweza ongezeka"},
    "by_distance": {EN: "by distance", SW: "kulingana na umbali"},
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
    # delivery location (rider)
    "ask_location": {EN: "📍 *Where should the rider bring it?*\n\nTap *Send location* below and pin the place "
                         "(home, office…). The fee depends on the distance from our pick-up point in town: "
                         "KES {low}–{high} within Nairobi.",
                     SW: "📍 *Rider akuletee wapi?*\n\nBonyeza *Send location* hapa chini u-pin mahali "
                         "(nyumbani, ofisi…). Bei inategemea umbali kutoka pick-up point yetu town: "
                         "KES {low}–{high} ndani ya Nairobi."},
    "location_howto": {EN: "To share it: tap 📎 (or +) → Location → Send your current location, or search the place.",
                       SW: "Kuituma: bonyeza 📎 (ama +) → Location → Send your current location, ama tafuta mahali."},
    "need_pin": {EN: "I need your location *pin* to work out the rider fee (a typed address won't work yet). "
                     "Send the pin, or reply with another delivery number.",
                 SW: "Nahitaji location *pin* yako nijue bei ya rider (address ya kuandika haitoshi bado). "
                     "Tuma pin, ama jibu na namba ya delivery ingine."},
    "location_fee": {EN: "📍 Got it{place}: about *{km} km* from town, so rider delivery is *{fee}*.",
                     SW: "📍 Sawa{place}: ni kama *{km} km* kutoka town, kwa hivyo rider ni *{fee}*."},
    "too_far": {EN: "📍 That's about {km} km from town. Our riders only cover Nairobi (up to {max} km) for now, "
                    "sorry. You can pick it up in town or use a pickup agent instead:",
                SW: "📍 Hapo ni kama {km} km kutoka town. Ma-rider wetu wanafika Nairobi pekee (hadi {max} km) "
                    "kwa sasa, pole. Unaweza pick-up town ama utumie pickup agent:"},
    "bad_pin": {EN: "That location didn't come through. Please send the pin again.",
                SW: "Hiyo location haijafika vizuri. Tafadhali tuma pin tena."},
    "pin_not_needed": {EN: "Thanks for the location 📍 I'll ask for it when you order rider delivery.",
                       SW: "Asante kwa location 📍 Nitaiuliza ukiorder na rider."},
    "ask_landmark": {EN: "Any house, building or landmark to help the rider find you? Type it, or tap Skip.",
                     SW: "Kuna jina la nyumba, building ama landmark ya kusaidia rider akupate? Iandike, ama bonyeza Skip."},
    "btn_skip": {EN: "Skip", SW: "Skip"},
    # customer name
    "ask_name": {EN: "👤 *What's your full name for this order?*", SW: "👤 *Order hii ni ya nani? Tuma majina yako kamili.*"},
    "ask_name_known": {EN: "👤 *Who's this order for?*\n\nTap to use *{name}*, or type a different full name.",
                       SW: "👤 *Order hii ni ya nani?*\n\nBonyeza utumie *{name}*, ama andika majina mengine kamili."},
    "bad_name": {EN: "Please send your full name (first and last name), e.g. Jane Wanjiku.",
                 SW: "Tafadhali tuma majina yako kamili (la kwanza na la mwisho), e.g. Jane Wanjiku."},
    "rem_location": {EN: "Your order is waiting: send your location pin for the rider, or CANCEL.",
                     SW: "Order yako bado iko: tuma location pin ya rider, ama CANCEL."},
    "rem_landmark": {EN: "Your order is waiting: type a landmark for the rider, or tap Skip.",
                     SW: "Order yako bado iko: andika landmark ya rider, ama bonyeza Skip."},
    "rem_name": {EN: "Your order is waiting: send your full name, or CANCEL.",
                 SW: "Order yako bado iko: tuma majina yako kamili, ama CANCEL."},
    # PDF receipt
    "doc_caption": {EN: "🧾 Your receipt for order #{id}", SW: "🧾 Risiti yako ya order #{id}"},
    "pdf_title": {EN: "Receipt", SW: "Risiti"},
    "pdf_customer": {EN: "Customer", SW: "Mteja"},
    "pdf_date": {EN: "Date paid", SW: "Tarehe ya malipo"},
    "pdf_mpesa": {EN: "Paid with M-Pesa", SW: "Imelipwa na M-Pesa"},
    "pdf_reference": {EN: "Reference", SW: "Reference"},
    "pdf_deliver_to": {EN: "Deliver to", SW: "Delivery kwa"},
    "pdf_landmark": {EN: "Landmark", SW: "Landmark"},
    "pdf_thanks": {EN: "Thank you for shopping with us!", SW: "Asante kwa kununua na sisi!"},
    "page_download": {EN: "Download receipt (PDF)", SW: "Download risiti (PDF)"},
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
