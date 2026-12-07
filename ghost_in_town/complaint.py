"""Dossier de plainte CNIL, généré à partir de l'historique enregistré pour une entreprise.

Le texte est prêt à coller dans le formulaire de plainte de la CNIL, avec en annexe la copie
intégrale des échanges (à joindre en PDF : « Imprimer » puis « Enregistrer au format PDF »).
"""

from __future__ import annotations

from datetime import date, timedelta

from . import classify, letters

CNIL_URL = "https://www.cnil.fr/fr/plaintes"


def _d(iso: str | None) -> str:
    return date.fromisoformat(iso[:10]).strftime("%d/%m/%Y") if iso else ""


def build(conn, slug: str, identity: letters.Identity, web: str = "") -> dict:
    rounds = conn.execute("SELECT * FROM requests WHERE slug = ? ORDER BY round", (slug,)).fetchall()
    task = conn.execute("SELECT * FROM manual_tasks WHERE slug = ?", (slug,)).fetchone()
    if not rounds:
        if task is None or not task["id_wall"]:
            raise ValueError("Aucune demande envoyée à cette entreprise : rien à signaler à la CNIL.")
        name = task["name"]
        url = task["url"] or web
        topic = "Exigence systématique et disproportionnée de pièce d'identité sur le formulaire RGPD (articles 12.2 et 12.6 du RGPD)"
        ev_rows = conn.execute("SELECT at, kind, note FROM manual_events WHERE slug = ? ORDER BY at, id", (slug,)).fetchall()
        ev_date = _d(ev_rows[-1]["at"]) if ev_rows else _d(date.today().isoformat())
        text = f"""Objet : {topic}

Organisme mis en cause : {name}
Formulaire concerné : {url or '(non renseigné)'}

Plaignant : {identity.full_name} ({identity.email})

Madame, Monsieur,

Je souhaite porter à votre connaissance un obstacle à l'exercice de mes droits RGPD auprès de {name.rstrip(".")}.

Exposé des faits :
- Le {ev_date}, j'ai tenté d'exercer mes droits d'effacement (article 17 du RGPD) et d'opposition (article 21) auprès de {name}.
- Cet organisme ne publie aucune adresse email dédiée à l'exercice des droits et impose l'utilisation exclusive d'un formulaire web ({url or 'site officiel'}).
- Ce formulaire bloque toute soumission sans l'envoi préalable d'une copie de pièce d'identité officielle, sans qu'aucun doute raisonnable sur mon identité n'ait été caractérisé, en méconnaissance des articles 12, paragraphe 2, et 12, paragraphe 6, du RGPD ainsi que des recommandations de la CNIL.

Je vous demande d'intervenir auprès de {name} afin qu'il permette l'exercice de mes droits sans exiger de pièce d'identité disproportionnée et procède à l'effacement de mes données personnelles ainsi qu'à mon inscription sur sa liste d'opposition.

Pièces à joindre par vos soins à cette plainte :
- Une capture d'écran du formulaire exigeant la pièce d'identité (montrant l'URL : {url or 'adresse de la page'}).

Je vous prie d'agréer, Madame, Monsieur, l'expression de mes salutations distinguées.

{identity.full_name}
"""
        safe = "".join(c if c.isalnum() else "-" for c in name.lower()).strip("-")
        return {"subject": topic, "text": text, "filename": f"plainte-cnil-{safe}.txt", "cnil_url": CNIL_URL}
    msgs = conn.execute("SELECT * FROM messages WHERE slug = ? ORDER BY at, id", (slug,)).fetchall()
    name, email = rounds[-1]["broker_name"], rounds[-1]["email"]
    cats = {m["category"] for m in msgs if m["kind"] == "reply"}
    answered = any(m["kind"] == "reply" and m["category"] != "ack" for m in msgs)

    if "refused" in cats:
        topic = "Refus de donner suite à ma demande d'effacement et d'opposition (articles 17 et 21 du RGPD)"
    elif not answered:
        topic = "Absence de réponse à mes demandes d'exercice des droits (articles 12, 17 et 21 du RGPD)"
    else:
        topic = "Réponse insatisfaisante à ma demande d'exercice des droits (articles 12, 17 et 21 du RGPD)"

    facts = []
    for r in rounds:
        facts.append(f"- Le {_d(r['sent_at'])}, j'ai adressé à {name} ({r['email']}) une demande d'effacement de mes "
                     f"données personnelles (article 17 du RGPD) et d'opposition à leur traitement, y compris à des "
                     f"fins de prospection et de profilage (article 21), référence {r['reference']}.")
        own = [m for m in msgs if m["request_id"] == r["id"]]
        for m in own:
            if m["kind"] == "reminder":
                facts.append(f"- Le {_d(m['at'])}, faute de réponse, je l'ai relancé (référence {r['reference']}).")
            elif m["kind"] == "reply":
                label = classify.LABELS.get(m["category"] or "other", "Réponse")
                facts.append(f"- Le {_d(m['at'])}, j'ai reçu de {m['sender']} un message intitulé "
                             f"« {m['subject']} » ({label.lower()}).")
            elif m["kind"] == "bounce":
                facts.append(f"- Le {_d(m['at'])}, mon message n'a pas pu être remis à l'adresse {r['email']}.")
        if not any(m["kind"] == "reply" and m["category"] != "ack" for m in own):
            deadline = date.fromisoformat(r["sent_at"]) + timedelta(days=30)
            if deadline <= date.today():
                facts.append(f"- Je n'ai reçu aucune réponse sur le fond à cette demande. Le délai d'un mois prévu "
                             f"par l'article 12, paragraphe 3, du RGPD a expiré le {deadline.strftime('%d/%m/%Y')}.")

    text = f"""Objet : {topic}

Organisme mis en cause : {name}
Adresse utilisée pour mes demandes : {email}{chr(10) + "Site : " + web if web else ""}

Plaignant : {identity.full_name} ({identity.email})

Madame, Monsieur,

Je souhaite porter à votre connaissance les difficultés rencontrées dans l'exercice de mes droits auprès de {name.rstrip(".")}.

Exposé des faits :
{chr(10).join(facts)}

Je vous demande d'intervenir auprès de {name} afin qu'il donne suite à ma demande : effacement de mes données personnelles (article 17 du RGPD), prise en compte de mon opposition à leur traitement (article 21), inscription sur sa liste d'opposition afin qu'elles ne soient plus collectées à l'avenir, et information sur les destinataires et la source de ces données (articles 14, 15 et 19).

Vous trouverez en annexe la copie intégrale de nos échanges.

Je vous prie d'agréer, Madame, Monsieur, l'expression de mes salutations distinguées.

{identity.full_name}
"""
    annex = ["", "=" * 70, "ANNEXE : COPIE DES ÉCHANGES", "=" * 70]
    for m in msgs:
        who = f"De : {identity.email}\nÀ : {m['recipient']}" if m["direction"] == "out" else f"De : {m['sender']}"
        annex.append(f"\n--- {_d(m['at'])} ---\n{who}\nObjet : {m['subject']}\n\n{m['body'].strip()}")
    safe = "".join(c if c.isalnum() else "-" for c in name.lower()).strip("-")
    return {"subject": topic, "text": text + "\n".join(annex) + "\n",
            "filename": f"plainte-cnil-{safe}.txt", "cnil_url": CNIL_URL}
