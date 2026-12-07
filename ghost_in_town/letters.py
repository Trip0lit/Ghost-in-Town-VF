"""Courriers RGPD : demande d'effacement (art. 17 + opposition art. 21) et relance.

Textes adaptés des modèles de datarequests.org (licence CC0).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta


@dataclass
class Identity:
    full_name: str
    email: str
    address: str = ""
    phone: str = ""
    birth_date: str = ""
    other_emails: tuple[str, ...] = ()
    former_addresses: tuple[str, ...] = ()

    def minimized(self) -> Identity:
        """Version minimisée (nom + emails uniquement) : évite de divulguer adresse/téléphone aux régies pub."""
        return Identity(full_name=self.full_name, email=self.email, other_emails=self.other_emails)

    def lines(self, lang: str) -> str:
        fr = lang == "fr"
        rows = [("Nom" if fr else "Name", self.full_name), ("Email", self.email)]
        for e in self.other_emails:
            rows.append(("Autre email" if fr else "Other email", e))
        if self.address:
            rows.append(("Adresse" if fr else "Address", self.address))
        for a in self.former_addresses:
            rows.append(("Ancienne adresse" if fr else "Former address", a))
        if self.phone:
            rows.append(("Téléphone" if fr else "Phone", self.phone))
        if self.birth_date:
            rows.append(("Date de naissance" if fr else "Date of birth", self.birth_date))
        return "\n".join(f"- {k} : {v}" if fr else f"- {k}: {v}" for k, v in rows)


ERASURE_FR = """\
Madame, Monsieur,

Conformément à l'article 17 du Règlement général sur la protection des données (RGPD), je vous demande l'effacement sans délai de toutes les données à caractère personnel me concernant, au sens de l'article 4, paragraphe 1, du RGPD.

Si j'ai consenti au traitement de mes données, je retire ce consentement par la présente. En outre, je m'oppose au traitement des données me concernant, y compris au profilage et à la prospection, conformément à l'article 21, paragraphes 1 et 2, du RGPD.

Afin que mes données ne soient pas de nouveau collectées, achetées ou réintégrées dans vos fichiers à l'avenir, je vous demande d'inscrire mon identité sur votre liste d'opposition (liste de suppression), en ne conservant que les éléments strictement nécessaires à cette seule fin (par exemple mon adresse email sous forme hachée), conformément à l'article 21, paragraphe 3, du RGPD.

Si vous avez communiqué ces données à des tiers, vous devez leur notifier ma demande d'effacement conformément à l'article 19 du RGPD. Je vous demande également de m'indiquer l'identité de ces destinataires ainsi que la source auprès de laquelle vous avez obtenu mes données (articles 14, paragraphe 2, point f), et 15, paragraphe 1, point g), du RGPD).

Si vous refusez tout ou partie de cette demande, merci de m'en indiquer les motifs.

Conformément à l'article 12, paragraphe 3, du RGPD, vous devez me confirmer l'effacement dans les meilleurs délais et au plus tard dans un délai d'un mois à compter de la réception de la présente demande.

Afin de m'identifier, voici les informations dont vous pourriez disposer :
{identity}

À défaut de réponse dans le délai imparti, je me réserve le droit d'introduire une réclamation auprès de la Commission nationale de l'informatique et des libertés (CNIL).

Cordialement,
{name}
"""

ERASURE_EN = """\
Dear Sir or Madam,

Pursuant to Article 17 of the General Data Protection Regulation (GDPR), I hereby request the immediate erasure of all personal data concerning me, as defined in Article 4(1) GDPR.

If I have given consent to the processing of my personal data, I hereby withdraw it. Furthermore, I object to the processing of my personal data, including profiling and direct marketing, pursuant to Article 21(1) and 21(2) GDPR.

To ensure that my personal data is not collected, purchased or added to your records again in the future, I ask you to add me to your suppression list, keeping only the data strictly necessary for that sole purpose (for example a hashed version of my email address), in accordance with Article 21(3) GDPR.

If you have disclosed my personal data to third parties, you must inform each recipient of this erasure request pursuant to Article 19 GDPR. Please also inform me about these recipients as well as the source from which you obtained my personal data (Articles 14(2)(f) and 15(1)(g) GDPR).

If you refuse this request in whole or in part, please state your reasons.

Pursuant to Article 12(3) GDPR, you must confirm the erasure without undue delay and in any event within one month of receipt of this request.

To identify me, here is the information you may hold:
{identity}

Should you fail to respond within this period, I reserve the right to lodge a complaint with the competent supervisory authority (CNIL, France).

Kind regards,
{name}
"""

REMINDER_FR = """\
Madame, Monsieur,

Le {sent_date}, je vous ai adressé une demande d'effacement de mes données personnelles conformément à l'article 17 du RGPD (référence : {reference}). À ce jour, je n'ai reçu aucune réponse, alors que le délai d'un mois prévu à l'article 12, paragraphe 3, du RGPD est écoulé.

Je vous demande donc à nouveau de traiter ma demande et de me répondre dans un délai de deux semaines à compter de ce message. À défaut, j'introduirai une réclamation auprès de la CNIL.

Ma demande initiale figure ci-dessous.

Cordialement,
{name}

----- Demande initiale -----
{original}
"""

REMINDER_EN = """\
Dear Sir or Madam,

On {sent_date} I sent you a request for erasure of my personal data pursuant to Article 17 GDPR (reference: {reference}). I have not received any response, although the one-month period under Article 12(3) GDPR has expired.

I therefore ask you once more to process my request and to respond within two weeks of this message. Otherwise, I will lodge a complaint with the CNIL (French supervisory authority).

My original request is quoted below.

Kind regards,
{name}

----- Original request -----
{original}
"""


def _fmt(d: str | None, lang: str) -> str:
    if not d:
        return ""
    x = date.fromisoformat(d)
    return x.strftime("%d/%m/%Y") if lang == "fr" else x.isoformat()


def renewal_intro(previous: list[dict], lang: str) -> str:
    """Paragraphe d'introduction d'un renouvellement, adapté à l'historique avec l'entreprise.

    `previous` : demandes précédentes (round, reference, sent_at, status, replied_at), de la plus ancienne
    à la plus récente.
    """
    previous = [p for p in previous if p["status"] != "bounced"]  # jamais arrivées chez le destinataire
    if not previous:
        return ""
    fr = lang == "fr"
    last = previous[-1]
    unanswered = [p for p in previous if p["status"] == "no_response"]
    if last["status"] == "no_response":
        items = "\n".join(f"- {_fmt(p['sent_at'], lang)} ({'réf.' if fr else 'ref.'} {p['reference']})"
                           for p in unanswered)
        n = len(previous) + 1
        if fr:
            return (f"Je vous adresse ma {n}e demande d'effacement. Les demandes suivantes, ainsi que leurs relances, "
                    f"sont restées sans réponse, en violation de l'article 12, paragraphe 3, du RGPD :\n{items}\n\n"
                    "Je conserve la trace de ces envois. Sans réponse de votre part dans le délai légal d'un mois, "
                    "j'introduirai une réclamation auprès de la CNIL sans nouvel avertissement.\n\n")
        return (f"This is my request number {n} for erasure. The following requests, and their reminders, have "
                f"received no response, in breach of Article 12(3) GDPR:\n{items}\n\n"
                "I keep records of these messages. Should you fail to respond within the legal one-month period, "
                "I will lodge a complaint with the CNIL (French supervisory authority) without further notice.\n\n")
    replied = _fmt(last.get("replied_at"), lang)
    if fr:
        answered = f", demande à laquelle vous avez répondu le {replied}" if replied else ""
        return (f"Le {_fmt(last['sent_at'], lang)}, je vous ai demandé l'effacement de mes données personnelles "
                f"(réf. {last['reference']}){answered}. Des données me concernant ayant pu être collectées ou "
                "obtenues à nouveau depuis, je renouvelle ma demande. Si c'est le cas, je vous demande de les effacer "
                "et de m'indiquer leur source, conformément à l'article 14, paragraphe 2, point f), du RGPD. Je vous "
                "demande également de vérifier que je figure bien sur votre liste d'opposition.\n\n")
    answered = f", to which you responded on {replied}" if replied else ""
    return (f"On {_fmt(last['sent_at'], lang)} I requested the erasure of my personal data "
            f"(ref. {last['reference']}){answered}. As personal data concerning me may have been collected or "
            "obtained again since then, I am renewing my request. If so, please erase it and inform me of its "
            "source, pursuant to Article 14(2)(f) GDPR. Please also make sure that I am on your suppression list.\n\n")


ERASURE_KEEP_ACCOUNT_FR = """\
Madame, Monsieur,

Je précise que je limite volontairement cette demande : je détiens (ou suis susceptible de détenir) un compte actif auprès de vos services et je NE demande PAS sa fermeture ni la suppression des données nécessaires à son fonctionnement.

En revanche, conformément aux articles 17 et 21 du Règlement général sur la protection des données (RGPD), je m'oppose à tout profilage, ciblage publicitaire, prospection commerciale, vente ou partage de mes données personnelles avec des tiers, et je retire tout consentement donné à ces fins.

Je vous demande également d'effacer sans délai toute donnée personnelle me concernant détenue en dehors de mon compte (notamment toute donnée achetée ou obtenue auprès de courtiers en données, de partenaires tiers ou d'autres sites/applications) et d'inscrire mon adresse sur votre liste d'opposition publicitaire (article 21, paragraphe 3, du RGPD).

Si vous avez communiqué ces données à des tiers, merci de leur notifier cette demande (article 19) et de m'indiquer leur identité ainsi que l'origine des données (articles 14(2)(f) et 15(1)(g)).

Conformément à l'article 12, paragraphe 3, du RGPD, merci de me confirmer la prise en compte de cette demande sous un mois.

Informations permettant d'identifier mes données :
{identity}

À défaut de réponse dans le délai imparti, je me réserve le droit de saisir la CNIL.

Cordialement,
{name}
"""

ERASURE_KEEP_ACCOUNT_EN = """\
Dear Sir or Madam,

I am deliberately limiting this request: I hold (or may hold) an active account with your service and I am NOT asking you to close it or delete the content I keep inside that account.

However, pursuant to Articles 17 and 21 of the General Data Protection Regulation (GDPR), I object to any profiling, targeted advertising, direct marketing, sale or sharing of my personal data with third parties, and I withdraw any consent previously given for those purposes.

I also request the erasure of any personal data you hold about me outside that account (such as data obtained from data brokers, third-party partners, or other websites and apps), and inclusion on your advertising suppression list (Article 21(3) GDPR).

If you have disclosed such data to third parties, please notify them (Article 19) and inform me of the recipients and source of the data (Articles 14(2)(f) and 15(1)(g) GDPR).

Pursuant to Article 12(3) GDPR, please confirm the action taken within one month of receipt.

Details to locate my records:
{identity}

Should you fail to respond within this period, I reserve the right to lodge a complaint with the CNIL (French supervisory authority).

Kind regards,
{name}
"""


def erasure(identity: Identity, lang: str, reference: str,
            previous: list[dict] | None = None, keep_account: bool = False) -> tuple[str, str]:
    effective = [p for p in (previous or []) if p.get("status") != "bounced"]
    if lang == "fr":
        if keep_account:
            subject = (f"Opposition au ciblage et effacement des données hors compte (art. 17 & 21 RGPD) – réf. {reference}")
            body, greeting = ERASURE_KEEP_ACCOUNT_FR, "Madame, Monsieur,\n\n"
        else:
            subject = (f"Renouvellement : demande d'effacement de données personnelles (art. 17 RGPD) – réf. {reference}"
                       if effective else
                       f"Demande d'effacement de données personnelles (art. 17 RGPD) – réf. {reference}")
            body, greeting = ERASURE_FR, "Madame, Monsieur,\n\n"
    else:
        if keep_account:
            subject = (f"Objection to targeted advertising and erasure of off-account data (Art. 17 & 21 GDPR) – ref. {reference}")
            body, greeting = ERASURE_KEEP_ACCOUNT_EN, "Dear Sir or Madam,\n\n"
        else:
            subject = (f"Renewed request for erasure of personal data (Art. 17 GDPR) – ref. {reference}"
                       if effective else
                       f"Request for erasure of personal data (Art. 17 GDPR) – ref. {reference}")
            body, greeting = ERASURE_EN, "Dear Sir or Madam,\n\n"
    text = body.format(identity=identity.lines(lang), name=identity.full_name)
    intro = renewal_intro(effective, lang)
    if intro:
        text = text.replace(greeting, greeting + intro, 1)
    return subject, text


def id_wall_email(identity: Identity, lang: str, reference: str, form_url: str = "") -> tuple[str, str]:
    """Courrier RGPD envoyé par email lorsqu'un formulaire web exige abusivement une pièce d'identité."""
    subj, base = erasure(identity, lang, reference)
    if lang == "fr":
        note = (
            f"Remarque importante : votre formulaire en ligne"
            f"{' (' + form_url + ')' if form_url else ''} impose l'envoi d'une pièce d'identité pour "
            f"soumettre une demande, ce que je refuse conformément à l'article 12, paragraphe 6, du RGPD "
            f"et aux recommandations de la CNIL (l'envoi depuis l'adresse email concernée suffisant à "
            f"prouver que j'en suis titulaire). Je formule donc ma demande directement par écrit à cette adresse.\n\n"
        )
        return subj, base.replace("Madame, Monsieur,\n\n", "Madame, Monsieur,\n\n" + note, 1)
    note = (
        f"Important notice: your online webform"
        f"{' (' + form_url + ')' if form_url else ''} requires uploading a government ID document to "
        f"submit a request, which I decline pursuant to Article 12(6) GDPR (sending this request from "
        f"the email address concerned already demonstrates ownership). I am therefore submitting my "
        f"request directly in writing to your privacy contact address.\n\n"
    )
    return subj, base.replace("Dear Sir or Madam,\n\n", "Dear Sir or Madam,\n\n" + note, 1)


def reminder(identity: Identity, lang: str, reference: str, sent: date,
             original: str) -> tuple[str, str]:
    if lang == "fr":
        subject = f"Relance : demande d'effacement (art. 17 RGPD) sans réponse – réf. {reference}"
        body, d = REMINDER_FR, sent.strftime("%d/%m/%Y")
    else:
        subject = f"Reminder: unanswered erasure request (Art. 17 GDPR) – ref. {reference}"
        body, d = REMINDER_EN, sent.isoformat()
    return subject, body.format(sent_date=d, reference=reference,
                                name=identity.full_name, original=original)


def reply_templates(identity: Identity, lang: str, reference: str, today: date | None = None) -> list[dict]:
    """Modèles de réponse rapide dans un fil (pièce d'identité, formulaire, confirmation, mise en demeure J+7)."""
    fr = lang == "fr"
    deadline = (today or date.today()) + timedelta(days=7)
    deadline_str = deadline.strftime("%d/%m/%Y") if fr else deadline.isoformat()
    if fr:
        return [
            {
                "id": "id_pushback",
                "label": "Contester la pièce d'identité (art. 12.6)",
                "body": (
                    f"Madame, Monsieur,\n\n"
                    f"Suite à votre réponse concernant ma demande d'effacement (réf. {reference}), "
                    f"je vous rappelle que conformément à l'article 12, paragraphe 6, du RGPD et aux "
                    f"recommandations de la CNIL, la copie d'une pièce d'identité ne peut être exigée "
                    f"qu'en cas de doute raisonnable sur l'identité du demandeur.\n\n"
                    f"Ma demande étant envoyée depuis l'adresse email concernée ({identity.email}), "
                    f"celle-ci suffit à prouver que j'en suis titulaire. Merci donc de procéder à "
                    f"l'effacement des données liées à cette adresse (ou de m'indiquer précisément "
                    f"quel doute justifierait un justificatif supplémentaire).\n\n"
                    f"Cordialement,\n{identity.full_name}"
                ),
            },
            {
                "id": "form_pushback",
                "label": "Maintenir par email malgré un formulaire (art. 12.2)",
                "body": (
                    f"Madame, Monsieur,\n\n"
                    f"Suite à votre réponse (réf. {reference}), je vous rappelle que conformément à "
                    f"l'article 12, paragraphe 2, du RGPD, un responsable de traitement doit faciliter "
                    f"l'exercice des droits et ne peut pas imposer l'utilisation exclusive d'un formulaire "
                    f"en ligne ni la création d'un compte lorsque la demande formulée par email est claire "
                    f"et complète.\n\n"
                    f"Je vous prie donc de bien vouloir traiter ma demande d'effacement (art. 17) et "
                    f"d'opposition (art. 21) directement sur la base de cet email dans le délai légal "
                    f"d'un mois.\n\n"
                    f"Cordialement,\n{identity.full_name}"
                ),
            },
            {
                "id": "confirm",
                "label": "Confirmer la demande d'effacement",
                "body": (
                    f"Madame, Monsieur,\n\n"
                    f"Je vous confirme ma demande d'effacement intégral de toutes les données personnelles "
                    f"associées à mon adresse ({identity.email}) ainsi que mon inscription sur votre liste "
                    f"d'opposition (réf. {reference}).\n\n"
                    f"Merci de me confirmer par écrit une fois l'opération effectuée.\n\n"
                    f"Cordialement,\n{identity.full_name}"
                ),
            },
            {
                "id": "no_extra_info",
                "label": "Pas d'ID pub / effacer via mon email",
                "body": (
                    f"Madame, Monsieur,\n\n"
                    f"Suite à votre réponse concernant ma demande (réf. {reference}), je ne dispose pas "
                    f"d'identifiant publicitaire, de numéro client ni d'autre identifiant technique à vous "
                    f"communiquer.\n\n"
                    f"Conformément aux articles 17 et 21 du RGPD, merci de supprimer toutes les données "
                    f"associées à mon adresse email ({identity.email}) et à mon nom ({identity.full_name}), "
                    f"d'inscrire cette adresse sur votre liste d'opposition, ou de me confirmer par écrit "
                    f"que vous ne détenez aucune donnée me concernant.\n\n"
                    f"Cordialement,\n{identity.full_name}"
                ),
            },
            {
                "id": "final_notice",
                "label": "Mise en demeure finale (7 jours avant CNIL)",
                "body": (
                    f"Madame, Monsieur,\n\n"
                    f"Suite à vos réponses concernant ma demande d'exercice des droits RGPD (réf. {reference}), "
                    f"je constate que vous maintenez votre refus ou des exigences disproportionnées.\n\n"
                    f"Je souhaite régler cette situation directement avec vous. Je vous mets en demeure "
                    f"de procéder à l'effacement de mes données (art. 17), à mon inscription sur liste "
                    f"d'opposition (art. 21) — ou de confirmer par écrit l'absence de données — au plus tard "
                    f"le {deadline_str}.\n\n"
                    f"À défaut d'exécution à cette date, je déposerai une réclamation formelle auprès de la "
                    f"CNIL en y joignant l'intégralité de nos échanges.\n\n"
                    f"Cordialement,\n{identity.full_name}"
                ),
            },
        ]
    return [
        {
            "id": "id_pushback",
            "label": "Contester la pièce d'identité (Art. 12(6) EN)",
            "body": (
                f"Dear Sir or Madam,\n\n"
                f"Regarding my erasure request (ref. {reference}), please note that under Article 12(6) GDPR "
                f"and CNIL guidance, a copy of an ID document may only be requested where you have reasonable "
                f"doubts concerning the identity of the requester.\n\n"
                f"Because this request is sent directly from the email address concerned ({identity.email}), "
                f"ownership of this address is already demonstrated. Please process the erasure of all data "
                f"linked to it without requiring an ID copy, or specify the exact reasonable doubt you hold.\n\n"
                f"Kind regards,\n{identity.full_name}"
            ),
        },
        {
            "id": "form_pushback",
            "label": "Maintenir par email malgré un formulaire (Art. 12(2) EN)",
            "body": (
                f"Dear Sir or Madam,\n\n"
                f"Regarding my erasure request (ref. {reference}), under Article 12(2) GDPR a controller must "
                f"facilitate the exercise of data subject rights and cannot mandate the exclusive use of a "
                f"webform when a clear request has already been submitted by email.\n\n"
                f"Please process my Article 17 erasure and Article 21 objection request directly from this "
                f"email within the statutory one-month period.\n\n"
                f"Kind regards,\n{identity.full_name}"
            ),
        },
        {
            "id": "confirm",
            "label": "Confirmer la demande (EN)",
            "body": (
                f"Dear Sir or Madam,\n\n"
                f"I hereby confirm my request for full erasure of all personal data linked to my email "
                f"address ({identity.email}) and inclusion on your suppression list (ref. {reference}).\n\n"
                f"Please confirm in writing once completed.\n\n"
                f"Kind regards,\n{identity.full_name}"
            ),
        },
        {
            "id": "no_extra_info",
            "label": "Pas d'ID pub / effacer via email (EN)",
            "body": (
                f"Dear Sir or Madam,\n\n"
                f"Regarding my erasure request (ref. {reference}), I do not have a cookie ID, advertising ID, "
                f"or account number to provide.\n\n"
                f"Pursuant to Articles 17 and 21 GDPR, please erase all personal data associated with my email "
                f"address ({identity.email}) and name ({identity.full_name}), add my email to your suppression "
                f"list, or confirm in writing that you hold no personal data concerning me.\n\n"
                f"Kind regards,\n{identity.full_name}"
            ),
        },
        {
            "id": "final_notice",
            "label": "Mise en demeure finale (7 jours avant CNIL · EN)",
            "body": (
                f"Dear Sir or Madam,\n\n"
                f"Regarding my GDPR rights request (ref. {reference}), you have declined or stalled it again.\n\n"
                f"I would like to settle this with you directly. Please carry out the erasure (Art. 17) and "
                f"objection/suppression (Art. 21) — or confirm in writing that you hold no data concerning me — "
                f"no later than {deadline_str}.\n\n"
                f"If the request remains unfulfilled after that date, I will file a formal complaint with the "
                f"CNIL (French supervisory authority) and include our complete correspondence.\n\n"
                f"Kind regards,\n{identity.full_name}"
            ),
        },
    ]
