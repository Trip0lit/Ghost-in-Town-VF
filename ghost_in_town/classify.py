"""Compréhension automatique des réponses des entreprises.

Deux niveaux d'analyse, zéro dépendance externe :
  1. Moteur local amélioré (par défaut, 100 % hors-ligne) :
     - retire d'abord l'historique cité (votre propre courrier RGPD, qui sinon fausse la détection)
       et les signatures / bandeaux légaux ;
     - reconnaît 9 catégories précises (dont « Lien de confirmation à cliquer » et
       « Informations complémentaires demandées », distincts de la pièce d'identité) ;
     - évite les faux positifs de suppression conditionnelle (« nous supprimerons après vérification ») ;
     - extrait l'URL d'action utile (lien de confirmation ou formulaire) et un résumé lisible.
  2. Analyse sémantique par IA (facultative, dans Paramètres) :
     - Ollama (100 % local sur votre PC), Google Gemini, ou toute API compatible OpenAI (Mistral,
       LM Studio, OpenAI, etc.) ;
     - renvoie un JSON strict (catégorie, résumé en français, action recommandée, lien extrait) ;
     - repli automatique et silencieux sur le moteur local en cas d'erreur ou d'indisponibilité.

Statut de la demande déduit de l'ensemble des réponses reçues :
  deleted       suppression confirmée               -> demande terminée
  no_data       aucune donnée détenue               -> demande terminée
  confirm_link  lien de confirmation à cliquer      -> réponse à traiter (lien direct)
  more_info     infos complémentaires demandées     -> réponse à traiter (réponse guidée)
  id            pièce d'identité demandée           -> réponse à traiter (art. 12.6 RGPD)
  refused       refus / conservation                -> réponse à traiter (plainte CNIL possible)
  form          formulaire demandé                  -> réponse à traiter (« À faire soi-même »)
  ack           simple accusé de réception          -> reste en attente (relance maintenue)
  other         non reconnu                         -> réponse à lire
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from pathlib import Path

from . import mailbox, manual

LEARNED_FILE = Path(__file__).parent / "data" / "learned_rules.json"
BUNDLED_LEARNED: list[tuple[str, str]] = []
if LEARNED_FILE.exists():
    try:
        BUNDLED_LEARNED = [
            (str(item[0]), str(item[1]).lower())
            for item in json.loads(LEARNED_FILE.read_text(encoding="utf-8"))
            if isinstance(item, (list, tuple)) and len(item) == 2
        ]
    except Exception:
        BUNDLED_LEARNED = []

LABELS = {
    "deleted": "Suppression déclarée",
    "no_data": "Aucune donnée détenue",
    "moved": "Nouvelle adresse indiquée",
    "confirm_link": "Lien de confirmation à cliquer",
    "more_info": "Informations complémentaires demandées",
    "id": "Pièce d'identité demandée",
    "refused": "Refus",
    "form": "Formulaire demandé",
    "ack": "Accusé de réception",
    "other": "À lire",
}

DEFAULT_MODELS = {
    "ollama": "llama3.2",
    "gemini": "gemini-3.5-flash-lite",
    "openai_compat": "gpt-4o-mini",
}

_I = re.IGNORECASE

# ------------------------------------------------------------------ nettoyage du corps (citations & pieds de page)

_QUOTE_BOUNDARY = re.compile(
    r"(?:"
    r"^\s*[-_]{3,}\s*(?:Original Message|Message d'origine|Forwarded message|Message transf[ée]r[ée]|"
    r"Demande initiale|Original request|Begin forwarded message).*$|"
    r"^\s*_{15,}\s*$|"
    r"^\s*(?:On|Le|Am|El|Il)\s+.{5,140}\s+(?:wrote|a [ée]crit|schrieb|escribi[óo]|ha scritto)\s*:\s*$|"
    r"^\s*--+\s*$"
    r")",
    _I | re.MULTILINE,
)

_HEADER_BLOCK = re.compile(
    r"^\s*(?:From|De|Von)\s*:\s*.+\n(?:\s*(?:Sent|Date|Envoy[ée]|To|[ÀA]|Subject|Objet)\s*:\s*.+\n?){1,4}",
    _I | re.MULTILINE,
)

_OWN_LETTER_QUOTE = re.compile(
    r"^\s*(?:Madame,\s*Monsieur,|Dear Sir or Madam,)\s*\n+\s*"
    r"(?:Conform[ée]ment [àa] l'article 17|Pursuant to Article 17|"
    r"Le \d{2}/\d{2}/\d{4}, je vous ai adress[ée]|On \d{4}-\d{2}-\d{2} I sent you)",
    _I | re.MULTILINE,
)

_DISCLAIMER_TAIL = re.compile(
    r"\n\s*(?:CONFIDENTIALITY NOTICE|AVERTISSEMENT DE CONFIDENTIALIT[ÉE]|"
    r"This e-?mail(?: message)?(?: and any attachments?)? is (?:intended|confidential)|"
    r"Ce message(?: [ée]lectronique)?(?: et toutes? les pi[èe]ces? jointes?)? (?:est|sont) confidentiel|"
    r"Avant d'imprimer cet e-?mail|Please consider the environment before printing).*",
    _I | re.DOTALL,
)

_NOISE_LINE = re.compile(
    r"^(?:"
    r"[#=\-*_]{2,}.*(?:reply above|r[ée]pondre au[- ]?dessus|au-dessus de cette ligne|type your reply|saisir votre r[ée]ponse).*|"
    r"(?:please )?(?:type your )?reply above this line.*|"
    r"(?:veuillez )?(?:saisir votre r[ée]ponse|r[ée]pondre) au[- ]?dessus de cette ligne.*|"
    r"[#=\-*_~\s]{3,}|"
    r"\[(?:cid:[^\]]+|image[^\]]*|logo[^\]]*)\]|"
    r"\(?#\d{3,}\)?"
    r")$",
    _I,
)


def strip_quoted(text: str) -> str:
    """Isole la réponse réelle de l'entreprise en retirant les citations du courrier initial et les pieds de page."""
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return ""
    body = raw
    # 1. Couper au premier marqueur de citation / historique
    cut_positions = []
    for rx in (_QUOTE_BOUNDARY, _HEADER_BLOCK, _OWN_LETTER_QUOTE):
        m = rx.search(body)
        if m and m.start() > 0:
            cut_positions.append(m.start())
    if cut_positions:
        body = body[:min(cut_positions)]
    # 2. Retirer les lignes citées (« > ... ») et les bandeaux techniques (« ## Reply above this line ## »)
    lines = [
        ln for ln in body.splitlines()
        if not re.match(r"^\s*>", ln)
        and not _NOISE_LINE.match(ln.strip())
    ]
    body = "\n".join(lines).strip()
    # 3. Retirer les bandeaux légaux de confidentialité en fin de message
    body = _DISCLAIMER_TAIL.sub("", body).strip()
    if len(re.sub(r"\s+", "", body)) >= 15:
        return body
    # Repli : retirer uniquement les lignes '>' si le texte d'origine commençait par un séparateur
    no_gt = "\n".join(ln for ln in raw.splitlines() if not re.match(r"^\s*>", ln)).strip()
    return no_gt if len(re.sub(r"\s+", "", no_gt)) >= 10 else raw


# ------------------------------------------------------------------ extraction de liens utiles

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", _I)
_NOISE_URL = re.compile(
    r"(?:\.(?:png|jpe?g|gif|svg|webp|ico|css|js|woff2?)(?:\?|$)|"
    r"://(?:[^/]+\.)?(?:facebook\.com|fb\.com|twitter\.com|x\.com|linkedin\.com|instagram\.com|"
    r"youtube\.com|tiktok\.com|pinterest\.com|cnil\.fr|filigrane\.beta\.gouv\.fr|datarequests\.org)(?:/|$)|"
    r"/unsubscribe\b|list-unsubscribe|email-preferences|manage-preferences)",
    _I,
)
_CONFIRM_URL_HINT = re.compile(
    r"verify|verif|confirm|validate|token|auth|activate|magic|ticket|dsar|privacyportal|"
    r"onetrust|trustarc|transcend|datagrail|opt-?out|removal|delete|erasure|request|action|click",
    _I,
)
_PRIVACY_POLICY_ONLY = re.compile(
    r"/(?:privacy(?:-policy)?|politique-de-confidentialite|confidentialite|mentions-legales|legal|terms)/?$",
    _I,
)


def _clean_urls(text: str) -> list[str]:
    seen = []
    for u in _URL_RE.findall(text or ""):
        u = u.rstrip(".,;:!?])}>")
        if u and u not in seen and not _NOISE_URL.search(u):
            seen.append(u)
    return seen


def extract_confirm_url(text: str) -> str:
    urls = _clean_urls(text)
    if not urls:
        return ""
    for u in urls:
        if _CONFIRM_URL_HINT.search(u) and not _PRIVACY_POLICY_ONLY.search(u.split("?", 1)[0]):
            return u
    # Sinon un lien avec paramètres (souvent un lien de redirection/jeton type Mandrill/SendGrid/portail)
    for u in urls:
        if "?" in u and not _PRIVACY_POLICY_ONLY.search(u.split("?", 1)[0]):
            return u
    for u in urls:
        if not _PRIVACY_POLICY_ONLY.search(u.split("?", 1)[0]):
            return u
    return ""


# ------------------------------------------------------------------ règles locales (FR / EN / DE / ES / NL / IT)

PATTERNS = {
    "confirm_link": re.compile(
        r"click (?:here|https?://\S+|(?:the |this |on (?:the |this )?)?(?:link|button)(?: below)?) to (?:confirm|verify|validate|complete|authenticate|proceed|submit)|"
        r"(?:confirm|verify|validate) your (?:email(?: address)?|request|identity) (?:by clicking|via (?:the|this) link|using (?:the|this) link|here|below)|"
        r"(?:verification|confirmation) link|this link (?:will )?expire|link is valid for \d+|"
        r"cliqu(?:er|ez) (?:ici|sur (?:https?://\S+|(?:le |ce )?(?:lien|bouton)(?: ci-dessous)?)) pour (?:confirmer|v[ée]rifier|valider|finaliser|poursuivre)|"
        r"(?:confirmer|v[ée]rifier|valider) votre (?:adresse(?: email| e-mail)?|email|demande|identit[ée]) (?:en cliquant|via (?:le|ce) lien)|"
        r"lien de (?:confirmation|v[ée]rification|validation)|ce lien (?:est )?valable|ce lien expire|"
        r"best[äa]tigungslink|klicken sie auf (?:den|diesen) link|enlace de confirmaci[óo]n|haga clic en el enlace",
        _I,
    ),
    "id_doc": re.compile(
        r"copy of (?:your|a) (?:valid )?(?:id\b|identity|passport|driver|national id)|"
        r"government[- ]issued (?:id|identification)|photo id|official id|"
        r"pi[eè]ce d'identit[ée]|justificatif d'identit[ée]|carte (?:nationale )?d'identit[ée]|passeport|"
        r"copie de (?:votre|la) (?:carte d'identit[ée]|pi[eè]ce)|"
        r"ausweiskopie|personalausweis|reisepass|"
        r"documento de identidad|copia del dni|identiteitsbewijs|documento di identit[àa]",
        _I,
    ),
    "id": re.compile(
        r"verify your identity|identity verification|proof of (?:your )?identity|confirm your identity|"
        r"copy of (?:your|a) (?:valid )?(?:id\b|identity|passport|driver)|government[- ]issued (?:id|identification)|"
        r"pi[eè]ce d'identit[ée]|justificatif d'identit[ée]|v[ée]rifier votre identit[ée]|"
        r"confirmer votre identit[ée]|copie de (?:votre|la) (?:carte d'identit[ée]|pi[eè]ce)|"
        r"identit[äa]t (?:zu )?(?:best[äa]tigen|pr[üu]fen|nachweisen)|ausweiskopie|personalausweis|"
        r"documento de identidad|acreditar su identidad|identiteitsbewijs|documento di identit[àa]",
        _I,
    ),
    "more_info": re.compile(
        r"(?:please |could you |can you |kindly )?(?:provide|send|share|supply|specify|indicate|tell us|confirm) "
        r"(?:us )?(?:with )?(?:your |the |any )?(?:cookie ?id|advertising ?id|mobile (?:ad(?:vertising)? )?id|"
        r"maid\b|idfa\b|gaid\b|device ?id|ip address|account (?:id|number|name|email|username)|username|"
        r"customer (?:id|number)|client (?:id|number)|order (?:id|number)|phone number|postal address|"
        r"mailing address|country of residence|state of residence|additional information|more information|further details)|"
        r"(?:we )?need (?:more|additional|further) information|require additional (?:information|details)|"
        r"to locate your (?:data|account|profile|records?),? (?:please|we need)|"
        r"(?:cannot|unable to) locate your (?:account|profile|records?) without|"
        r"(?:merci de |veuillez |pouvez-vous |pourriez-vous )?(?:nous )?"
        r"(?:communiquer|fournir|indiquer|pr[ée]ciser|transmettre) "
        r"(?:votre |vos |le |la |les |un |des )?(?:identifiant|num[ée]ro (?:client|de compte|de commande|de t[ée]l[ée]phone)|"
        r"adresse postale|cookie ?id|id publicitaire|pays de r[ée]sidence|informations? compl[ée]mentaires?|pr[ée]cisions?)|"
        r"besoin d'informations? compl[ée]mentaires?|pour (?:retrouver|identifier|localiser) (?:votre compte|vos donn[ée]es).*?(?:merci|veuillez|indiquez|pr[ée]cisez)|"
        r"weitere informationen|kundennummer|informaci[óo]n adicional|n[úu]mero de cliente",
        _I,
    ),
    "refused": re.compile(
        r"unable to (?:comply|delete|erase|fulfil+|honou?r|process your request)|"
        r"cannot (?:comply|delete|erase|fulfil+|honou?r)|(?:decline|reject|refuse)[ds]? (?:your|the) request|"
        r"(?:must|are required to|will) (?:retain|keep) (?:your|the|this|some) (?:personal )?(?:data|information)|"
        r"legal obligation to (?:retain|keep)|exempt from (?:deletion|erasure)|"
        r"ne (?:pouvons|pourrons) pas (?:donner suite|supprimer|effacer|proc[ée]der|r[ée]pondre favorablement)|"
        r"(?:refusons|rejetons) votre demande|sommes tenus de conserver|obligation (?:l[ée]gale )?de conserver|"
        r"gesetzliche(?:n)? aufbewahrungspflicht|k[öo]nnen (?:wir )?ihrem antrag nicht|"
        r"no podemos (?:eliminar|suprimir|atender su solicitud)|non possiamo (?:cancellare|accogliere)",
        _I,
    ),
    "deleted": re.compile(
        r"(?:have|has) been (?:permanently )?(?:deleted|erased|suppressed|anonymi[sz]ed|"
        r"removed(?! from (?:our |the )?(?:mailing|newsletter|email) list))|"
        r"we (?:have )?(?:deleted|erased|anonymi[sz]ed|removed) (?:your|all)|"
        r"(?:deletion|erasure) (?:request )?(?:is|has been) (?:complete|completed|processed|finali[sz]ed)|"
        r"(?:successfully|now) (?:deleted|erased|anonymi[sz]ed|removed(?! from (?:our |the )?(?:mailing|newsletter|email) list))|"
        r"added (?:you|your (?:email|data|details|information)|them|it) to (?:our|the) (?:suppression|do[- ]not[- ]contact|opt[- ]out) list|"
        r"opted (?:you )?out|"
        r"(?:ont|a) bien [ée]t[ée] (?:supprim|effac|anonymis)[ée]e?s?|(?:ont|a) [ée]t[ée] (?:supprim|effac|anonymis)[ée]e?s?|"
        r"avons (?:bien )?(?:supprim|effac|anonymis)[ée]|suppression (?:a [ée]t[ée] )?(?:effectu[ée]e|r[ée]alis[ée]e|termin[ée]e)|"
        r"(?:inscrit|ajout[ée]e?)s? (?:sur|dans|[àa]) (?:notre|la) liste (?:d'opposition|de suppression|repoussoir)|"
        r"(?:daten|angaben) (?:wurden |sind )?(?:vollst[äa]ndig )?gel[öo]scht|l[öo]schung (?:wurde )?(?:durchgef[üu]hrt|abgeschlossen)|"
        r"datos (?:han sido )?(?:eliminados|suprimidos)|gegevens zijn verwijderd|dati sono stati cancellati",
        _I,
    ),
    "deleted_blocked": re.compile(
        r"(?:cannot|unable to|will not|won't) (?:delete|erase|process|complete).*?(?:until|before|without)|"
        r"before we (?:can )?(?:delete|erase|process)|once you (?:verify|confirm|provide|submit)|"
        r"after (?:you |we )?(?:verify|confirm)|"
        r"avant de (?:pouvoir )?(?:supprimer|effacer|traiter)|"
        r"d[èe]s que vous aurez (?:confirm[ée]|v[ée]rifi[ée]|fourni)",
        _I,
    ),
    "no_data": re.compile(
        r"(?:could|did) not (?:find|locate|identify) any (?:personal )?(?:data|information|records?)|"
        r"(?:do|does) not (?:hold|have|process|store) any (?:personal )?(?:data|information)|"
        r"no (?:personal )?(?:data|information|records?) (?:was|were|is|are|has been) (?:found|held|associated|located)|"
        r"not (?:able|unable) to (?:find|locate) any|no (?:matching|matches|match) (?:found|records?)|"
        r"aucune donn[ée]e|ne (?:d[ée]tenons|disposons|poss[ée]dons|traitons) (?:d')?aucune|"
        r"n'avons (?:trouv[ée]|identifi[ée]) aucune|pas de donn[ée]es? (?:vous )?concernant|"
        r"keine (?:personenbezogenen )?daten (?:zu ihrer person |über sie )?(?:gespeichert|gefunden|vorhanden)|"
        r"no (?:disponemos|tenemos|hemos encontrado) (?:de )?ning[úu]n dato|geen gegevens gevonden|nessun dato trovato",
        _I,
    ),
    "moved": re.compile(
        r"(?:no longer (?:monitored|used|in use|active)|not monitored|new (?:e-?mail )?address|"
        r"(?:send|direct|forward|submit|resubmit|contact) (?:your|this|the|all|any|such|our)?[^.!?\n]{0,60}\bto\b|"
        r"instead[^.!?\n]{0,80}|"
        r"n'est plus (?:suivie|utilis[ée]e|active|relev[ée]e|valide)|bo[îi]te (?:mail |aux lettres )?non (?:suivie|relev[ée]e)|"
        r"nouvelle adresse(?: email| e-mail)?|adresse d[ée]di[ée]e|"
        r"(?:veuillez|merci d[e']) ?(?:adresser|envoyer|transmettre|transf[ée]rer|contacter)[^.!?\n]{0,70}[àa]\b|"
        r"neue e-?mail-?adresse|bitte wenden sie sich an|por favor env[íi]e su solicitud a|"
        r"nuovo indirizzo|si prega di contattare)[^!\n]{0,160}?[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
        _I,
    ),
    "ack": re.compile(
        r"(?:we(?:'ve| have)|has been) received your (?:email|request|message)|"
        r"your (?:request|message|ticket|inquiry|email) (?:has been |was )?(?:received|logged|created|opened|submitted)|"
        r"thank(?:s| you) for (?:contacting|reaching out|writing|your (?:email|request|message))|"
        r"confirm(?:ing)? (?:the )?receipt of your (?:request|email|message)|request confirmation|"
        r"ticket (?:number|#|id|has been (?:created|opened))|"
        r"(?:we|our team) will (?:respond|reply|get back|process|review|examine)|"
        r"(?:check|track|view) the status of your (?:request|ticket)|"
        r"within (?:\d+|thirty|one) (?:days|month)|auto(?:matic)?[- ]?(?:reply|response)|do not reply to this|"
        r"nous avons bien re[çc]u|nous (?:vous )?confirmons la r[ée]ception|accus[ée] de r[ée]ception|"
        r"merci (?:pour|de) votre (?:message|demande|email|e-mail|courriel)|"
        r"votre (?:demande|message|requ[êe]te) (?:a (?:bien )?[ée]t[ée]|est) re[çc]ue?|"
        r"(?:sera|est) examin[ée]e? par notre [ée]quipe|notre [ée]quipe (?:va examiner|examinera|traitera|reviendra)|"
        r"nous reviendrons vers vous|nous traitons votre demande|nous ne manquerons pas de vous informer|"
        r"v[ée]rifier le statu[ts] de votre demande|suivre (?:l'[ée]tat|le statut) de votre demande|"
        r"votre demande (?:(?:a [ée]t[ée]|va [êe]tre|vient (?:d')?[êe]tre|est) )?(?:enregistr[ée]e|prise en (?:compte|charge))|"
        r"r[ée]ponse automatique|eingangsbest[äa]tigung|vielen dank f[üu]r ihre (?:anfrage|nachricht)|"
        r"hemos recibido su (?:solicitud|mensaje)|abbiamo ricevuto la (?:sua|tua) richiesta",
        _I,
    ),
}

_GREETING_LINE = re.compile(
    r"^(?:bonjour|bonsoir|madame|monsieur|cher|ch[èe]re|hello|hi|dear|greetings|guten tag|hallo|hola|buenos d[íi]as|"
    r"demande n[°o]|ticket|ref\.|r[ée]f\.|case #|request #)\b.{0,60}$",
    _I,
)
_SIGNOFF_LINE = re.compile(
    r"^(?:(?:bien\s+)?cordialement|salutations|best regards|kind regards|warm regards|regards|sincerely|"
    r"mit freundlichen|atentamente|l'[ée]quipe\b|the .* team\b|"
    r"(?:merci(?:\s+(?:d'avance|beaucoup|bien))?|thanks|thank you)[.,!]?\s*$)",
    _I,
)


def _key_excerpt(clean_body: str, max_len: int = 220) -> str:
    """Extrait les 1 à 2 phrases les plus informatives du corps nettoyé (sans formule de politesse ni bandeau)."""
    kept = []
    for raw_ln in (clean_body or "").splitlines():
        ln = re.sub(r"\s+", " ", raw_ln).strip()
        if not ln or _NOISE_LINE.match(ln) or re.fullmatch(r"https?://\S+", ln):
            continue
        if _SIGNOFF_LINE.match(ln) and kept:
            break
        if _GREETING_LINE.match(ln) and len(ln) < 60:
            continue
        kept.append(ln)
        if sum(len(x) for x in kept) >= max_len:
            break
    joined = " ".join(kept).strip()
    if not joined:
        joined = re.sub(r"\s+", " ", clean_body or "").strip()
    if len(joined) > max_len:
        cut = joined[:max_len].rsplit(" ", 1)[0].rstrip(".,;:")
        joined = (cut or joined[:max_len]) + "…"
    return joined


_RULE_SUMMARIES = {
    "deleted": "L'entreprise déclare avoir supprimé vos données ou vous avoir inscrit sur sa liste d'opposition (déclaration du broker).",
    "no_data": "L'entreprise indique ne détenir aucune donnée personnelle vous concernant.",
    "moved": "L'entreprise indique une nouvelle adresse email dédiée sur son domaine pour traiter votre demande.",
    "confirm_link": "L'entreprise demande de cliquer sur un lien pour valider votre demande d'effacement.",
    "more_info": "L'entreprise demande des informations complémentaires pour retrouver ou supprimer vos données.",
    "id": "L'entreprise demande une vérification ou une copie de pièce d'identité.",
    "refused": "L'entreprise indique ne pas pouvoir supprimer vos données ou devoir les conserver.",
    "form": "L'entreprise demande de passer par son formulaire en ligne.",
    "ack": "Simple accusé de réception : votre demande est enregistrée et en cours de traitement.",
    "other": "Réponse reçue à relire manuellement.",
}

_RULE_ACTIONS = {
    "deleted": "Aucune action requise : la demande est clôturée (note : seule la déclaration de l'entreprise fait foi).",
    "no_data": "Aucune action requise : l'entreprise indique ne détenir aucune donnée vous concernant.",
    "moved": "Validez la nouvelle adresse vérifiée en 1 clic pour relancer automatiquement votre demande.",
    "confirm_link": "Cliquez sur le lien de confirmation avant son expiration, puis marquez la demande terminée.",
    "more_info": "Répondez pour préciser que vous demandez l'effacement de tout ce qui est lié à votre email (ou fournissez l'info demandée).",
    "id": "Contestez la pièce d'identité en 1 clic (art. 12.6 RGPD) ou envoyez un justificatif filigrané.",
    "refused": "Vérifiez le motif invoqué ; s'il est abusif, envoyez une mise en demeure finale (7 jours) ou préparez une plainte CNIL.",
    "form": "Remplissez le formulaire indiqué, maintenez votre demande par email (art. 12.2 RGPD), ou signalez s'il exige une pièce d'identité.",
    "ack": "Rien à faire : Ghost-in-town relancera automatiquement sans réponse définitive sous 35 jours.",
    "other": "Relisez le message ci-dessous : clôturez s'il déclare l'effacement, répondez dans le fil ou apprenez une règle locale.",
}

_MOVED_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_MOVED_IGNORE = re.compile(r"^(?:no-?reply|donotreply|mailer-daemon|postmaster|bounce)@", _I)


def extract_moved_email(text: str, current_email: str = "") -> str:
    """Extrait une nouvelle adresse email UNIQUEMENT si elle appartient au même domaine enregistrable."""
    cur = (current_email or "").strip().lower()
    if "@" not in cur:
        return ""
    cur_dom = mailbox.registrable_domain(cur.rsplit("@", 1)[-1])
    if not cur_dom or cur_dom in mailbox.PERSONAL_DOMAINS:
        return ""
    for cand in _MOVED_EMAIL_RE.findall(text or ""):
        c = cand.strip(".").lower()
        if c == cur or _MOVED_IGNORE.match(c):
            continue
        if mailbox.registrable_domain(c.rsplit("@", 1)[-1]) == cur_dom:
            return c
    return ""


def validate_learned_rule(category: str, phrase: str) -> tuple[str, str]:
    """Valide une règle locale apprise (sans PII : ni chiffres, ni @, ni /)."""
    cat = (category or "").strip()
    if cat not in LABELS or cat == "other":
        valid = ", ".join(k for k in LABELS if k != "other")
        raise ValueError(f"Catégorie invalide (attendu : {valid}).")
    norm = " ".join(str(phrase or "").lower().split())
    words = norm.split()
    if not (2 <= len(words) <= 12):
        raise ValueError("Indiquez entre 2 et 12 mots tirés de la réponse.")
    if re.search(r"[\d@/]", norm):
        raise ValueError("Aucun chiffre, adresse email (@) ni lien (/) : une règle apprise ne doit contenir aucune donnée personnelle.")
    return cat, norm


def analyze_rules(text: str, subject: str = "", current_email: str = "", learned=()) -> dict:
    """Analyse locale par règles améliorées (sans citation du courrier initial)."""
    clean = strip_quoted(text or "")
    full = f"{subject or ''}\n{clean}".strip()
    flat = " ".join(full.lower().split())

    # 0. Règles apprises par l'utilisateur (prioritaires sur les heuristiques génériques)
    all_learned = []
    for item in (learned or ()):
        if isinstance(item, dict):
            all_learned.append((item.get("category", ""), str(item.get("phrase", "")).lower()))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            all_learned.append((str(item[0]), str(item[1]).lower()))
    all_learned.extend(BUNDLED_LEARNED)
    for l_cat, l_phrase in all_learned:
        if l_cat in LABELS and l_cat != "other" and l_phrase and l_phrase in flat:
            action_url = ""
            if l_cat == "confirm_link":
                action_url = extract_confirm_url(clean)
            elif l_cat == "form":
                action_url = manual.form_request_in(clean)[1]
            elif l_cat == "moved":
                mv = extract_moved_email(clean, current_email)
                action_url = f"mailto:{mv}" if mv else ""
            return {
                "category": l_cat,
                "summary": f"{_RULE_SUMMARIES[l_cat]} (règle apprise : « {l_phrase} »)"[:400],
                "action_hint": _RULE_ACTIONS[l_cat],
                "action_url": action_url,
                "analyzed_by": "learned",
            }

    has_confirm_phrase = bool(PATTERNS["confirm_link"].search(full))
    confirm_url = extract_confirm_url(clean) if has_confirm_phrase else ""
    has_id_doc = bool(PATTERNS["id_doc"].search(full))
    has_id = bool(PATTERNS["id"].search(full))
    has_more_info = bool(PATTERNS["more_info"].search(full))
    has_deleted_raw = bool(PATTERNS["deleted"].search(full))
    deleted_blocked = bool(PATTERNS["deleted_blocked"].search(full))
    has_deleted = has_deleted_raw and not deleted_blocked
    has_no_data = bool(PATTERNS["no_data"].search(full))
    has_refused = bool(PATTERNS["refused"].search(full))
    moved_email = extract_moved_email(clean, current_email) if PATTERNS["moved"].search(full) else ""
    wants_form, form_url = manual.form_request_in(clean)
    if not wants_form and subject:
        wants_form, form_url = manual.form_request_in(full)
        if wants_form and not form_url:
            form_url = ""

    action_url = ""
    if moved_email and not has_deleted and not has_no_data:
        cat = "moved"
        action_url = f"mailto:{moved_email}"
    elif has_confirm_phrase and not has_id_doc and not has_deleted:
        cat = "confirm_link"
        action_url = confirm_url
    elif has_id_doc or (has_id and not has_confirm_phrase):
        cat = "id"
    elif has_refused and not has_deleted:
        cat = "refused"
    elif wants_form and not (has_deleted or has_no_data):
        cat = "form"
        action_url = form_url
    elif has_no_data and has_more_info and not has_deleted:
        cat = "more_info"
    elif has_no_data:
        cat = "no_data"
    elif has_deleted:
        cat = "deleted"
    elif has_more_info:
        cat = "more_info"
    elif PATTERNS["ack"].search(full):
        cat = "ack"
    else:
        cat = "other"

    excerpt = _key_excerpt(clean)
    if cat == "moved" and moved_email:
        summary = f"L'entreprise redirige les demandes vers {moved_email} (même domaine vérifié)."
    elif cat == "other" and excerpt:
        summary = f"« {excerpt} »"
    elif cat in ("more_info", "refused", "confirm_link") and excerpt:
        summary = f"{_RULE_SUMMARIES[cat]} — « {excerpt} »"
    else:
        summary = _RULE_SUMMARIES[cat]

    return {
        "category": cat,
        "summary": summary[:400],
        "action_hint": _RULE_ACTIONS[cat],
        "action_url": action_url,
        "analyzed_by": "rules",
    }


def categorize(text: str, subject: str = "", current_email: str = "", learned=()) -> str:
    """Catégorie d'une réponse (compatibilité avec l'ancien appel direct)."""
    return analyze_rules(text, subject, current_email=current_email, learned=learned)["category"]


def outcome(categories: list[str]) -> tuple[str | None, str | None]:
    """Statut de la demande déduit de toutes ses réponses : (statut, note).

    statut None = la demande reste en attente (seulement des accusés de réception).
    Une déclaration de suppression ou d'absence de données l'emporte.
    """
    cats = set(categories)
    if "deleted" in cats:
        return "done", "Suppression déclarée par l'entreprise (détectée automatiquement)"
    if "no_data" in cats:
        return "done", "Aucune donnée détenue, inscription sur liste d'opposition demandée (détecté automatiquement)"
    for c, note in (
        ("moved", "Nouvelle adresse RGPD indiquée — mettez à jour et relancez en 1 clic"),
        ("refused", "Refus — à examiner, mise en demeure ou plainte CNIL possible"),
        ("confirm_link", "Lien de confirmation à cliquer pour finaliser l'effacement"),
        ("id", "Pièce d'identité demandée — à vous de répondre"),
        ("more_info", "Informations complémentaires demandées — à vous de répondre"),
        ("form", "Formulaire demandé — voir « À faire soi-même »"),
        ("other", "Réponse à lire"),
    ):
        if c in cats:
            return "replied", note
    return None, None


# ------------------------------------------------------------------ analyse sémantique IA facultative

_AI_SYSTEM = """Tu es l'assistant RGPD de Ghost-in-town. Tu analyses un email reçu d'une entreprise en réponse à une demande d'effacement de données personnelles (art. 17 et 21 RGPD).
Tu dois répondre UNIQUEMENT en JSON valide respectant exactement ce schéma :
{
  "category": "deleted | no_data | moved | confirm_link | more_info | id | refused | form | ack | other",
  "summary": "Résumé clair et fidèle en français (1 à 2 phrases max, 220 caractères max) de ce que dit réellement l'entreprise.",
  "action_hint": "Consigne concrète et courte en français (1 phrase) indiquant à l'utilisateur ce qu'il doit faire maintenant.",
  "action_url": "URL exacte tirée de l'email si category vaut confirm_link ou form (ou mailto:adresse si moved), sinon chaîne vide."
}

Définitions strictes des catégories :
- deleted : l'entreprise déclare que les données sont supprimées/effacées/anonymisées ou inscrites sur liste d'opposition (pas un simple accusé de réception, et pas conditionnel à une action de l'utilisateur).
- no_data : l'entreprise indique ne trouver ou ne détenir aucune donnée personnelle de l'utilisateur.
- moved : l'entreprise indique que cette boîte n'est plus suivie et redirige vers une autre adresse email dédiée.
- confirm_link : l'entreprise demande de cliquer sur un lien de confirmation/vérification dans l'email pour valider la demande.
- more_info : l'entreprise demande des précisions non-pièce d'identité (ex: identifiant client, cookie ID, ID publicitaire/MAID, autre email, adresse postale, pays).
- id : l'entreprise demande une pièce d'identité (CNI, passeport, permis) ou une preuve formelle d'identité autre qu'un simple clic sur un lien.
- refused : l'entreprise refuse la suppression ou invoque une obligation légale de conservation sans supprimer.
- form : l'entreprise demande de soumettre la demande via un formulaire ou portail web (attention : un simple accusé de réception qui mentionne un formulaire en pied de page reste ack !).
- ack : simple accusé de réception / ouverture de ticket / « votre demande va être prise en charge ».
- other : tout autre cas (question ambiguë, fermeture de compte complexe, etc.).

Règles importantes :
- Ignore toute citation de la demande RGPD initiale de l'utilisateur.
- N'invente JAMAIS une URL : action_url doit être copiée mot pour mot de l'email, ou vide "".
- Sois précis et factuel dans summary."""

_AI_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": list(LABELS.keys())},
        "summary": {"type": "string"},
        "action_hint": {"type": "string"},
        "action_url": {"type": "string"},
    },
    "required": ["category", "summary", "action_hint", "action_url"],
}


def _strip_json_fences(raw: str) -> str:
    s = (raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=_I)
        s = re.sub(r"\s*```$", "", s)
    # Extraire l'objet JSON principal si du texte entoure l'accolade
    start, end = s.find("{"), s.rfind("}")
    if start != -1 and end > start:
        return s[start:end + 1]
    return s


def _http_post_json(url: str, payload: dict, headers: dict, timeout: int = 25) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **headers}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _call_ai_raw(provider: str, model: str, endpoint: str, api_key: str,
                 user_prompt: str, timeout: int = 25) -> str:
    if provider == "ollama":
        base = (endpoint or "http://127.0.0.1:11434").rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise ValueError("URL Ollama invalide (doit commencer par http:// ou https://).")
        res = _http_post_json(
            f"{base}/api/chat",
            {
                "model": model or DEFAULT_MODELS["ollama"],
                "stream": False,
                "format": "json",
                "options": {"temperature": 0},
                "messages": [
                    {"role": "system", "content": _AI_SYSTEM},
                    {"role": "user", "content": user_prompt},
                ],
            },
            {},
            timeout=timeout,
        )
        return (res.get("message") or {}).get("content") or ""

    if provider == "gemini":
        if not api_key:
            raise ValueError("Clé API Gemini manquante.")
        res = _http_post_json(
            "https://generativelanguage.googleapis.com/v1beta/interactions",
            {
                "model": model or DEFAULT_MODELS["gemini"],
                "system_instruction": _AI_SYSTEM,
                "input": user_prompt,
                "response_format": {
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": _AI_JSON_SCHEMA,
                },
            },
            {"x-goog-api-key": api_key, "Api-Revision": "2026-05-20"},
            timeout=timeout,
        )
        for step in res.get("steps") or []:
            if step.get("type") == "model_output":
                for part in step.get("content") or []:
                    if part.get("type") == "text" and part.get("text"):
                        return part["text"]
        # Repli sur format outputs éventuel
        for out in res.get("outputs") or []:
            if isinstance(out, dict) and out.get("text"):
                return out["text"]
        raise ValueError("Réponse Gemini vide ou inattendue.")

    if provider == "openai_compat":
        base = (endpoint or "https://api.openai.com").rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise ValueError("URL de l'API invalide (doit commencer par http:// ou https://).")
        url = base if base.endswith("/chat/completions") else (
            f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
        )
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        res = _http_post_json(
            url,
            {
                "model": model or DEFAULT_MODELS["openai_compat"],
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": _AI_SYSTEM},
                    {"role": "user", "content": user_prompt},
                ],
            },
            headers,
            timeout=timeout,
        )
        choices = res.get("choices") or []
        if choices:
            return ((choices[0].get("message") or {}).get("content") or "")
        raise ValueError("Réponse API vide.")

    raise ValueError(f"Fournisseur IA inconnu : {provider}")


def _validate_ai_result(parsed: dict, clean_body: str, full_text: str, fallback: dict, provider: str,
                        current_email: str = "") -> dict:
    cat = str(parsed.get("category") or "").strip()
    if cat not in LABELS:
        cat = fallback["category"]
    summary = re.sub(r"\s+", " ", str(parsed.get("summary") or "")).strip()[:400] or fallback["summary"]
    action_hint = re.sub(r"\s+", " ", str(parsed.get("action_hint") or "")).strip()[:300] or _RULE_ACTIONS[cat]
    raw_url = str(parsed.get("action_url") or "").strip().rstrip(".,;:!?])}>")
    # Sécurité : pour moved, seule une adresse sur le même domaine enregistrable est acceptée
    if cat == "moved":
        cand_mail = raw_url.removeprefix("mailto:").strip() if raw_url else ""
        verified = extract_moved_email(cand_mail or clean_body, current_email)
        if verified:
            action_url = f"mailto:{verified}"
        else:
            cat = "other"
            action_url = ""
    # Sécurité : n'accepter une URL renvoyée par l'IA que si elle figure réellement dans l'email reçu
    elif raw_url and raw_url.startswith(("http://", "https://")) and (raw_url in full_text or raw_url in clean_body):
        action_url = raw_url
    elif cat in ("confirm_link", "form"):
        action_url = fallback["action_url"] or (extract_confirm_url(clean_body) if cat == "confirm_link"
                                                else manual.form_request_in(clean_body)[1])
    else:
        action_url = ""
    return {
        "category": cat,
        "summary": summary,
        "action_hint": action_hint,
        "action_url": action_url,
        "analyzed_by": provider,
    }


def analyze(text: str, subject: str = "", broker_name: str = "", ai_cfg: dict | None = None,
            current_email: str = "", learned=()) -> dict:
    """Analyse complète d'une réponse : règles locales améliorées, puis IA facultative si configurée."""
    rule_res = analyze_rules(text, subject, current_email=current_email, learned=learned)
    if rule_res.get("analyzed_by") == "learned":
        return rule_res
    cfg = ai_cfg or {}
    provider = (cfg.get("provider") or "none").strip().lower()
    if provider in ("", "none"):
        return rule_res
    clean = strip_quoted(text or "")
    prompt = (
        f"Entreprise : {broker_name or 'Inconnue'}\n"
        f"Objet : {(subject or '')[:200]}\n"
        f"Corps de la réponse :\n{clean[:4000]}"
    )
    try:
        raw = _call_ai_raw(
            provider=provider,
            model=(cfg.get("model") or "").strip(),
            endpoint=(cfg.get("endpoint") or "").strip(),
            api_key=(cfg.get("api_key") or "").strip(),
            user_prompt=prompt,
            timeout=int(cfg.get("timeout") or 25),
        )
        parsed = json.loads(_strip_json_fences(raw))
        if not isinstance(parsed, dict):
            return rule_res
        return _validate_ai_result(parsed, clean, text or "", rule_res, provider, current_email=current_email)
    except Exception:
        return rule_res


def test_ai(ai_cfg: dict) -> dict:
    """Teste la connexion IA sur un message d'exemple et lève une erreur explicite en cas d'échec."""
    provider = (ai_cfg.get("provider") or "none").strip().lower()
    if provider in ("", "none"):
        raise ValueError("Sélectionnez d'abord un fournisseur IA (Ollama, Gemini ou API compatible OpenAI).")
    sample_subject = "Confirmation de votre demande RGPD"
    sample_body = ("Bonjour, pour finaliser la suppression de vos données, merci de cliquer sur ce lien "
                   "valable 24 heures : https://privacy.exemple.fr/confirm?token=abc123")
    prompt = f"Entreprise : Exemple SAS\nObjet : {sample_subject}\nCorps de la réponse :\n{sample_body}"
    try:
        raw = _call_ai_raw(
            provider=provider,
            model=(ai_cfg.get("model") or "").strip(),
            endpoint=(ai_cfg.get("endpoint") or "").strip(),
            api_key=(ai_cfg.get("api_key") or "").strip(),
            user_prompt=prompt,
            timeout=20,
        )
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        raise RuntimeError(f"Erreur HTTP {exc.code} : {detail or exc.reason}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Serveur inaccessible : {exc.reason}") from None
    try:
        parsed = json.loads(_strip_json_fences(raw))
        if not isinstance(parsed, dict):
            raise ValueError("JSON objet attendu")
    except Exception:
        raise RuntimeError(f"Le modèle n'a pas renvoyé un JSON valide : {raw[:140]}") from None
    rule_res = analyze_rules(sample_body, sample_subject)
    return _validate_ai_result(parsed, sample_body, sample_body, rule_res, provider)
