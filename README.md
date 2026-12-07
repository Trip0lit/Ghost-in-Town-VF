# Ghost-in-town

**Une alternative gratuite, open source et 100 % locale aux services payants de suppression de données (Incogni, DeleteMe…), pensée pour la France et le RGPD.**

Ghost-in-town s'exécute directement sur votre ordinateur, sans abonnement, sans serveur intermédiaire et **sans aucune dépendance Python externe** (bibliothèque standard Python uniquement). Vos données personnelles, votre historique (`ghost.db`) et vos identifiants ne quittent jamais votre machine.

> [!IMPORTANT]
> **Principe fondamental :** Ghost-in-town n'est pas un service SaaS. Les demandes partent directement depuis votre propre adresse email (SMTP) et les réponses sont lues et rangées directement dans votre boîte mail (IMAP).

---

## Comment fonctionne le logiciel ?

À chaque passage (automatique ou manuel), Ghost-in-town orchestre le cycle complet de vos droits RGPD (**effacement art. 17**, **opposition & liste de suppression art. 21**, **notification aux tiers art. 19**, **origine des données art. 14(2)(f) / 15(1)(g)**) :

```mermaid
flowchart LR
    A["1. Envoi RGPD<br/>(max 10/jour, FR & ajouts prioritaires)"] --> B["2. Surveillance IMAP<br/>& rangement hors boîte de réception"]
    B --> C{"Type de retour ?"}
    C -- "Suppression / Aucune donnée" --> D["Clôturée automatiquement"]
    C -- "Accusé de réception" --> E["Reste en attente"]
    C -- "Lien / Infos / ID / Formulaire / Refus" --> F["Carte d'action guidée<br/>+ réponse en 1 clic"]
    C -- "Adresse invalide (rebond)" --> G["Recherche auto du vrai mail<br/>ou passage en formulaire"]
    E -- "J+35 sans suite" --> H["3. Relance automatique"]
    H -- "+15 jours sans réponse" --> I["4. Dossier plainte CNIL prêt"]
    D -- "J+90 (réglable)" --> J["5. Renouvellement adapté<br/>à l'historique"]
```

---

## Les 6 grands piliers fonctionnels

### 1. Catalogue de Data Brokers & démarches manuelles
- **Base intégrée issue de [datarequests.org](https://www.datarequests.org)** ([datenanfragen/data](https://github.com/datenanfragen/data), licence CC0), complétée par une **sélection vérifiée de brokers français et B2B** (`ghost_in_town/data/curated_brokers.json` : Sirdata, Mediapost, Solocal, Infobel, AVANCI, IDAIA/EasyFichiers, ITL, Zecible, Ogury, Acxiom, Ellisphere, Experian, Kaspr, Lusha, Apollo, ZoomInfo, etc.) qui partent **en priorité**.
- **Packs complémentaires activables en 1 clic** (dans *Paramètres*) :
  - **Courtiers européens vérifiés** (`eu_brokers.json`, DE/ES/IT/AT/Nordics) ;
  - **Registre officiel Californie CPPA** (`cppa_brokers.json`, +540 courtiers internationaux dédupliqués, actualisable via `brokers --update-cppa`) ;
  - **Grandes plateformes** (`platforms.json`, liens directs *Exporter mes données* / *Fermer le compte*).
- **Protection des comptes actifs (`⚠ compte`) & mode « Garder le compte »** : les entreprises grand public sont **désactivées par défaut** et disposent d'un sélecteur **« Garder le compte (pub/tiers) »** (opposition art. 21 + effacement des données tierces sans fermer le compte) vs **« Effacement total »**.
- **Minimisation des données** : par défaut, les régies publicitaires et les entreprises issues de *Ma boîte mail* ne reçoivent que votre **nom et votre email** (sans divulguer inutilement votre adresse postale ni votre téléphone).
- **Démarches à faire soi-même & mur pièce d'identité (`noid` / `id_wall`)** : suivi dédié pour les acteurs imposant un formulaire web ou un courrier postal (dont **Bloctel**, **Liste Robinson**, **PagesJaunes**, **La Poste**, **Google Search**), avec lien direct, copie de vos coordonnées en 1 clic, **courrier postal prêt à imprimer**, rappel automatique, et bouton **« Exige une pièce d'identité »** (bascule par email art. 12.6 RGPD ou déblocage direct du dossier CNIL si aucun email n'existe).
- **Ajouts personnalisés** : depuis l'interface ou via un fichier `mes_brokers.csv` (`slug,name,email,web,language`).

---

### 2. « Ma boîte mail » : nettoyer les entreprises qui ont votre adresse
En plus des data brokers, Ghost-in-town peut cartographier tous les services qui vous ont déjà écrit — **en ne lisant que les en-têtes IMAP** (expéditeur, objet, date, en-tête `List-Unsubscribe`), jamais le corps de vos emails privés.

1. **Analyse & classement par secteur** : regroupe automatiquement par entreprise (en ignorant les adresses personnelles) dans des catégories (banques, crypto, administration, santé, shopping, voyage…). Aucune liste d'entreprises n'est intégrée : la liste vient uniquement de votre boîte, et le classement se fait sur des mots génériques du domaine, du nom et de l'objet des emails (seuls les comptes socle Google, Apple, Microsoft et Meta sont toujours reconnus, par sécurité).
2. **Détection de probabilité de compte & bouclier « Sensible »** : indique si un compte existe probablement (*forte*, *moyenne*, *faible*), signale les comptes sensibles (banques, impôts, santé, grandes plateformes) avec un bouclier et **ne les coche jamais par défaut**.
3. **Recherche automatique des vraies adresses DPO** : complète les adresses devinées (`dpo@…`) en interrogeant le cache `datarequests.org` puis les pages de confidentialité du site de l'entreprise.
4. **Validation explicite (`VALIDER`)** : les entreprises sélectionnées rejoignent la file d'envoi prioritaire et disposent de leur propre **Suivi boîte mail** et **Bilan boîte mail** (séparés des data brokers).
5. **Désinscription des newsletters** : exécute les désinscriptions officielles en un clic (RFC 8058) ou par `mailto:`, et propose le lien direct pour les autres.
6. **Comptes à fermer soi-même** : liste exportable (CSV / Markdown) avec lien vers la page de suppression de compte et rappel des accès liés au compte Google.

**Préférences personnelles (facultatif) :** un fichier `mes_preferences_boite.json` placé à côté de `config.toml` (exclu de git) préremplit vos choix :

```json
{
  "keep_domains": ["exemple-transport.fr"],
  "already_contacted": {"exemple-boutique.fr": "2025-01-15"},
  "known_contacts": {"exemple-boutique.fr": "dpo@exemple-boutique.fr"}
}
```

---

### 3. Compréhension intelligente des réponses & guidage par carte d'action
Chaque réponse reçue est automatiquement rattachée au bon fil (par référence `GIT-XXXXXX`, en-têtes de fil, domaine/sous-domaine frère ou portail tiers type OneTrust/Zendesk), **rangée hors de votre boîte de réception** dans votre libellé Gmail/IMAP (`Ghost-in-town`), puis analysée sur deux niveaux :

- **Moteur local amélioré (par défaut, 100 % hors-ligne)** :
  - supprime d'abord votre courrier RGPD cité, les bandeaux techniques (`## Reply above this line ##`) et les pieds de page légaux pour ne lire que la vraie réponse ;
  - classe en **10 catégories précises** (multilingue FR / EN / DE / ES / NL / IT) :
    - **Suppression déclarée** / **Aucune donnée détenue** → clôture automatique (en rappelant qu'il s'agit d'une déclaration du broker) ;
    - **Nouvelle adresse indiquée** (`moved`) → extrait automatiquement la nouvelle adresse **uniquement si elle appartient au même domaine** et propose la relance en 1 clic ;
    - **Accusé de réception** → reste en attente, la relance à J+35 reste active ;
    - **Lien de confirmation à cliquer** → extrait directement l'URL utile (en filtrant réseaux sociaux et liens marketing) ;
    - **Informations complémentaires demandées** (Cookie ID, MAID, n° client…) → modèle de réponse en 1 clic *« Pas d'ID pub / effacer via mon email »* ;
    - **Pièce d'identité demandée** → bouton en 1 clic pour contester une demande abusive (**art. 12.6 RGPD**) ou lien vers `filigrane.beta.gouv.fr` ;
    - **Formulaire demandé** → lien du formulaire, ajout dans *À faire soi-même*, contestation possible (**art. 12.2 RGPD**), bouton *« Exige une ID »* ou *« Pas un formulaire »* ;
    - **Refus** → **mise en demeure finale (délai 7 jours)** en cas d'insistance ou préparation directe du dossier CNIL ;
    - **À lire** → résumé extrait + **apprentissage local** (*« Apprendre au moteur local »*, 2 à 12 mots sans donnée personnelle, partageables via `share`).
- **Analyse sémantique par IA (facultative, au choix dans Paramètres)** :
  - **Ollama** (100 % local sur votre ordinateur), **Google Gemini** (`gemini-3.5-flash-lite` par défaut), ou toute **API compatible OpenAI** (Mistral, LM Studio, OpenAI…) ;
  - génère un résumé clair en français, l'action recommandée et le lien vérifié (anti-hallucination : seules les URL réellement présentes dans l'email sont acceptées), avec **repli automatique** sur le moteur local en cas d'erreur ;
  - bouton **Ré-analyser** disponible sur chaque fil et sur toute la base en 1 clic.

Dans chaque fil de discussion, une **carte d'action** en haut de page résume *« Ce que dit l'entreprise »* et affiche exactement le bouton correspondant à l'étape suivante, ainsi qu'un éditeur pour **répondre directement dans le fil** (avec 4 modèles juridiques FR/EN enregistrés automatiquement dans l'historique et l'annexe CNIL).

---

### 4. Détection des rebonds & « Trouver le vrai mail »
Lorsqu'une adresse email n'existe plus (DSN *Address not found* / `mailer-daemon`), Ghost-in-town :
1. classe automatiquement le rebond dans votre libellé et marque la demande en **Adresse invalide** ;
2. recherche automatiquement une **adresse RGPD de remplacement** (ou un formulaire) via `datarequests.org`, les redirections de changement de marque et la politique de confidentialité du site ;
3. vous permet de **valider et relancer en 1 clic**, de **basculer en formulaire**, ou de **désactiver** l'entreprise.

---

### 5. Recours CNIL prêt à l'emploi
Si une entreprise reste silencieuse après la relance (J+50 par défaut) ou refuse abusivement d'effacer vos données, le bouton **Préparer la plainte CNIL** génère un dossier complet prêt à copier/imprimer en PDF pour le [formulaire de plainte de la CNIL](https://www.cnil.fr/fr/adresser-une-plainte) :
- exposé chronologique daté avec toutes les références `GIT-XXXXXX`,
- fondements juridiques RGPD,
- **annexe intégrale** de tous les emails envoyés et reçus.

---

### 6. Suivi séparé, recherche unifiée & bilans mensuels
- **Navigation claire par périmètre** : *Data brokers* (Catalogue, Suivi, Bilans, À faire soi-même) et *Ma boîte mail* (Analyse & sélection, Suivi, Bilan), plus des raccourcis transversaux *À traiter · Tous* et *Statuts · Tous*.
- **Recherche unifiée instantanée** en haut du Tableau de bord : cherche simultanément dans vos fils de suivi, *Ma boîte mail* et le catalogue *Data brokers*.
- **Bilans mensuels** (dans l'interface et par email) : taux de réussite par catégorie, avancement par secteur sur votre boîte mail, export texte et **sauvegarde complète en JSON**.
- **Thème clair / sombre** intégré dans la barre supérieure.

---

## Guide d'installation & de prise en main

### Prérequis
- **Python 3.11 ou supérieur** et **Git**.
- Un compte email compatible SMTP/IMAP (ex. **Gmail** avec validation en 2 étapes).

### 1. Installer le logiciel

#### Sous Windows (PowerShell)
```powershell
winget install Python.Python.3.12
winget install Git.Git
```
Fermez puis rouvrez PowerShell, puis exécutez :
```powershell
cd $HOME\Documents
git clone https://github.com/Trip0lit/Ghost-in-Town-VF
cd Ghost-in-Town-VF
python -m ghost_in_town installer
```
La commande `installer` met en place :
- un raccourci **Ghost-in-town** sur votre Bureau (pour ouvrir l'interface web),
- un lancement discret à l'ouverture de session Windows,
- une tâche quotidienne de secours à `13:17`.

#### Sous macOS / Linux
```bash
cd ~/Documents
git clone https://github.com/Trip0lit/Ghost-in-Town-VF
cd Ghost-in-Town-VF
python3 -m ghost_in_town ui
```
Pour automatiser le passage quotidien (via `crontab -e`) :
```cron
17 13 * * * cd ~/Documents/ghost-in-town && python3 -m ghost_in_town run --log
```

---

### 2. Configurer votre accès email (et chiffrer le mot de passe)

Ouvrez l'interface (`http://127.0.0.1:8765`) puis allez dans **Paramètres** :

1. **Renseignez votre identité** (nom complet, email ; adresse/téléphone uniquement si vous souhaitez cibler les brokers d'adresses/crédit).
2. **Créez un mot de passe d'application Gmail** (ne saisissez jamais votre vrai mot de passe Gmail) :
   - Activez la **validation en 2 étapes** sur votre compte Google.
   - Créez un mot de passe dédié sur [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords) (nom : `Ghost-in-town`) et copiez le code de 16 lettres.
3. **Stockez-le de manière chiffrée dans le coffre de votre système** (recommandé, plutôt qu'en clair dans `config.toml`) :
   - **Windows (Gestionnaire d'identification — chiffré DPAPI)** :
     ```powershell
     cmdkey /generic:Ghost-in-town /user:votre.adresse@gmail.com /pass
     ```
   - **macOS (Trousseau d'accès / Keychain)** :
     ```bash
     security add-generic-password -U -s Ghost-in-town -a votre.adresse@gmail.com -w
     ```
   - Laissez ensuite le champ mot de passe vide dans Paramètres : Ghost-in-town le détecte automatiquement. *(Ordre de recherche : `config.toml`, puis variable d'environnement `GHOST_MAIL_PASSWORD`, puis coffre système Windows/macOS. Survolez **`mot de passe d'application ?`** dans Paramètres pour retrouver ces instructions et copier la commande pré-remplie en 1 clic.)*
4. Cliquez sur **Tester la connexion** puis sur **Enregistrer**.

> [!TIP]
> Avant le tout premier envoi réel, cliquez sur **Simulation (sans envoi)** en bas de *Paramètres* : les courriers sont écrits en fichiers `.eml` dans le dossier `outbox/` pour vous permettre de les relire tranquillement.

---

### 3. Utilisation au quotidien

| Action | Où cliquer | Effet |
| --- | --- | --- |
| **Relever & ranger** | Barre supérieure | Lit les nouveaux mails/rebonds, les analyse et les range dans votre libellé Gmail **sans envoyer** de nouvelle demande. |
| **Lancer maintenant →** | Barre supérieure | Relève et range les réponses, puis envoie jusqu'à votre limite quotidienne (10/jour par défaut). |
| **Traiter une réponse** | Tableau de bord / Suivi | Lit le résumé dans la carte d'action et clique sur l'action guidée (lien de confirmation, réponse juridique en 1 clic, formulaire, CNIL…). |
| **Réparer un rebond** | Tableau de bord / Suivi | Clique sur **Trouver le vrai mail**, puis **Enregistrer et relancer →** (ou **Passer en formulaire**). |
| **Nettoyer sa boîte mail** | Ma boîte mail | Lance l'analyse des en-têtes, coche **Garder** sur les comptes à conserver, puis **VALIDER** sur ceux à supprimer. |
| **Activer l'IA (facultatif)** | Paramètres → Compréhension | Choisit **Ollama** (local), **Gemini** ou **OpenAI-compat**, teste puis clique sur **Ré-analyser toutes les réponses existantes**. |

---

## Sécurité & Vie privée

- **100 % local** : le serveur web n'écoute que sur `127.0.0.1`, vérifie l'en-tête `Host` (protection contre le *DNS rebinding*), exige un jeton secret renouvelé à chaque démarrage (`X-Ghost-Token`) et applique une politique CSP stricte + `X-Frame-Options: DENY`.
- **Coffre système chiffré** : support natif du Gestionnaire d'identification Windows et du Trousseau d'accès macOS (pour le mot de passe mail et, si utilisé, la clé API IA sous `Ghost-in-town-AI`). Sur Linux/macOS, `config.toml` est écrit en permissions `0600`.
- **Protection réseau** : blocage SSRF (refus des IP privées/locales et des schémas non HTTP) lors de la recherche d'adresses DPO et des désinscriptions newsletters, délais d'expiration stricts sur SMTP/IMAP, et vérification de domaine sur les désinscriptions.
- **Contrôle total** : aucune suppression de compte sensible par défaut, validation explicite (`VALIDER`) avant ajout depuis *Ma boîte mail*, et possibilité de sauvegarder toute la base en JSON à tout moment.

---

## Ligne de commande & Serveur MCP (facultatif)

```bash
python -m ghost_in_town ui                     # ouvre l'interface web locale (port 8765)
python -m ghost_in_town run --dry-run          # simulation dans outbox/ sans envoi
python -m ghost_in_town run --log              # exécute un cycle et écrit dans ghost.log
python -m ghost_in_town status --all           # affiche l'état de toutes les demandes
python -m ghost_in_town bilan 2026-11          # affiche le bilan texte d'un mois donné
python -m ghost_in_town show GIT-1A2B3C        # affiche l'historique d'une demande
python -m ghost_in_town brokers --update       # met à jour la liste depuis datarequests.org
python -m ghost_in_town brokers --update-cppa  # met à jour le registre public CPPA (Californie)
python -m ghost_in_town teach deleted "votre fiche a ete purgee"  # apprend une règle locale
python -m ghost_in_town share                  # affiche vos règles apprises sans PII
python -m ghost_in_town noid <slug>            # signale un formulaire exigeant une pièce d'identité
python -m ghost_in_town mcp                    # lance le serveur MCP (JSON-RPC sur stdin/stdout)
```

Pour piloter Ghost-in-town depuis un assistant IA compatible **MCP** :

```json
{
  "mcpServers": {
    "ghost-in-town": {
      "command": "python",
      "args": ["-m", "ghost_in_town", "mcp"]
    }
  }
}
```

## Limites

- Seules les entreprises qui acceptent l'email sont contactées automatiquement. Celles qui imposent un formulaire ou un courrier sont suivies dans **À faire soi-même**.
- Une réponse envoyée depuis un domaine inconnu, sans référence `GIT-XXXXXX` ni citation du nom de l'entreprise, peut passer inaperçue : vous pouvez toujours changer le statut à la main dans l'onglet **Suivi**.
- Cet outil ne constitue pas un conseil juridique. Pour saisir la CNIL : [cnil.fr/fr/adresser-une-plainte](https://www.cnil.fr/fr/adresser-une-plainte).

## Tests

```bash
python -m unittest discover -s tests
```
