"""Catégorie (secteur) des entreprises trouvées dans la boîte mail, et repérage des comptes sensibles.

Un compte est « sensible » quand le supprimer a des conséquences lourdes ou irréversibles : argent
encore sur le compte, compte qui sert d'identité (boîte mail, téléphone, connexion à d'autres sites),
démarches administratives, dossier médical. Ils ne sont jamais cochés par défaut.
"""

from __future__ import annotations

import unicodedata

# Ordre d'affichage des catégories
SECTORS = [
    "Banque et assurance", "Crypto et trading", "Grandes plateformes", "Administration", "Santé",
    "Télécom et énergie", "Réseaux sociaux et rencontres", "Divertissement et jeux", "Shopping",
    "Voyage et transport", "Billetterie et sorties", "Logiciels et applis", "Études et emploi",
    "Logement", "Presse et newsletters", "Autre",
]

# Pourquoi chaque catégorie sensible l'est (affiché au survol du marqueur)
SENSITIVE_SECTORS = {
    "Banque et assurance": "Argent ou contrat en cours : videz le solde ou résiliez avant toute suppression.",
    "Crypto et trading": "Fonds en jeu : retirez tout avant de supprimer, une suppression peut bloquer l'argent restant.",
    "Grandes plateformes": "Compte socle : sa suppression efface aussi la boîte mail, les photos, les achats "
                           "et la connexion à d'autres sites.",
    "Administration": "Démarches officielles (impôts, aides, identité) : un compte souvent impossible ou risqué à supprimer.",
    "Santé": "Dossier médical, rendez-vous, résultats d'analyses : récupérez vos documents avant.",
}

# Aucune liste d'entreprises n'est intégrée : la liste vient uniquement de l'analyse de VOTRE boîte.
# Le classement repose sur des mots génériques présents dans le domaine (ci-dessous), puis dans le
# nom de l'expéditeur et l'objet des emails (KEYWORD_SECTORS). Un mot-clé avec un point vise le
# domaine exact (et ses sous-domaines) ; terminé par « - », un préfixe ; sinon, toute partie du
# domaine qui le contient.
#
# Seule exception, par sécurité : les comptes « socle » (boîte mail, téléphone, connexion à d'autres
# sites). Les supprimer par erreur ferait perdre l'accès à tout le reste, donc ils sont toujours
# reconnus comme sensibles.
DOMAIN_SECTORS = {
    # Comptes socle (sécurité)
    "google.com": "Grandes plateformes", "youtube.com": "Grandes plateformes", "apple.com": "Grandes plateformes",
    "icloud.com": "Grandes plateformes", "microsoft.com": "Grandes plateformes", "outlook.com": "Grandes plateformes",
    "live.com": "Grandes plateformes", "facebookmail.com": "Grandes plateformes", "instagram.com": "Grandes plateformes",
    "whatsapp.com": "Grandes plateformes",
    # Mots génériques
    "bank": "Banque et assurance", "banque": "Banque et assurance", "assur": "Banque et assurance",
    "mutuelle": "Banque et assurance", "credit": "Banque et assurance", "epargne": "Banque et assurance",
    "crypto": "Crypto et trading", "coin": "Crypto et trading", "bitcoin": "Crypto et trading",
    "trading": "Crypto et trading", "bourse": "Crypto et trading",
    "gouv.fr": "Administration", "impots": "Administration", "mairie": "Administration", "ville-": "Administration",
    "prefecture": "Administration",
    "sante": "Santé", "medical": "Santé", "pharma": "Santé", "clinique": "Santé", "hopital": "Santé",
    "labo": "Santé", "chu-": "Santé",
    "telecom": "Télécom et énergie", "energie": "Télécom et énergie", "energy": "Télécom et énergie",
    "travel": "Voyage et transport", "voyage": "Voyage et transport", "airline": "Voyage et transport",
    "hotel": "Voyage et transport",
    "ticket": "Billetterie et sorties", "billet": "Billetterie et sorties", "cinema": "Billetterie et sorties",
    "theatre": "Billetterie et sorties", "festival": "Billetterie et sorties", "musee": "Billetterie et sorties",
    "shop": "Shopping", "store": "Shopping", "boutique": "Shopping",
    "games": "Divertissement et jeux", "jeux": "Divertissement et jeux",
    "univ-": "Études et emploi", "universite": "Études et emploi", "ecole": "Études et emploi",
    "school": "Études et emploi", "campus": "Études et emploi", "emploi": "Études et emploi",
    "immo": "Logement", "logement": "Logement",
    "news": "Presse et newsletters", "journal": "Presse et newsletters",
}

# Repli sur le nom et les objets des emails quand le domaine est inconnu
KEYWORD_SECTORS = [
    ("Banque et assurance", ["banque", "bank", "assurance", "insurance", "mutuelle", "credit", "pret ", "epargne"]),
    ("Crypto et trading", ["crypto", "bitcoin", "ethereum", "wallet", "trading", "exchange", "paris sportif"]),
    ("Santé", ["rendez-vous medical", "laboratoire", "ordonnance", "medecin", "pharmacie", "clinique"]),
    ("Administration", ["impot", "prefecture", "allocation", "securite sociale", "mairie"]),
    ("Voyage et transport", ["vol ", "flight", "billet de train", "hotel", "voyage", "trip", "boarding"]),
    ("Billetterie et sorties", ["concert", "festival", "spectacle", "billetterie", "e-billet", "ticket", "cinema", "musee"]),
    ("Shopping", ["commande", "order", "livraison", "panier", "soldes", "promo"]),
    ("Divertissement et jeux", ["streaming", "game", "jeu ", "episode", "playlist", "film"]),
    ("Études et emploi", ["candidature", "universite", "etudiant", "formation", "emploi", "job"]),
    ("Presse et newsletters", ["newsletter", "hebdo", "lettre d'information", "digest", "weekly"]),
]


def _norm(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s or "") if unicodedata.category(c) != "Mn").lower()


def _matches(domain: str, keyword: str) -> bool:
    keyword = keyword.lower()
    if keyword.endswith("-"):                       # préfixe : ca-xxx.fr, univ-xxx.fr, ville-xxx.fr
        return any(label.startswith(keyword) for label in domain.split("."))
    if "." in keyword:
        return domain == keyword or domain.endswith("." + keyword)
    return any(keyword in label for label in domain.split("."))


def classify(domain: str, name: str = "", subjects: list[str] | None = None,
             category: str = "") -> tuple[str, str | None]:
    """(catégorie, raison de la sensibilité ou None)."""
    domain = (domain or "").lower()
    sector = None
    # le plus long mot-clé gagne
    for kw in sorted(DOMAIN_SECTORS, key=len, reverse=True):
        if _matches(domain, kw):
            sector = DOMAIN_SECTORS[kw]
            break
    if not sector:
        text = _norm(" ".join([name, *(subjects or [])]))
        sector = next((s for s, words in KEYWORD_SECTORS if any(w in text for w in words)), None)
    if not sector:
        sector = "Presse et newsletters" if category == "newsletter" else "Autre"
    return sector, SENSITIVE_SECTORS.get(sector)
