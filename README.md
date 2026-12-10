# WikiMastered

> [!IMPORTANT]
> **Projet arrêté (décembre 2026).** Ce dépôt n'est plus maintenu et il est archivé : plus de correctifs ni de nouvelles versions.

[![CI](https://github.com/MaKSiiMe/WikiMastered/actions/workflows/ci.yml/badge.svg)](https://github.com/MaKSiiMe/WikiMastered/actions/workflows/ci.yml)

Bot pour [WikiMasters](https://www.wiki-masters.com) : il repère les cartes vendues sous leur prix, les achète pour les revendre, complète tes collections et vend tes doublons. Il tourne dans Docker, passe par l'API JSON du site, sans navigateur, et rend compte sur Discord.

> [!CAUTION]
> **Ton compte est en jeu.** Les règles de la communauté WikiMasters (section 3) interdisent les bots et les scripts qui ouvrent des paquets, misent ou échangent à la place du joueur, avec des sanctions qui vont jusqu'au bannissement définitif. Ce projet automatise des mises et des ventes : il est concerné. Lis ces règles avant de te lancer. Si tu le fais tourner, le risque est pour ton compte, et rien ici ne le supprime.

Par défaut, `DRY_RUN=true` : rien n'est envoyé au site, le bot annonce seulement ce qu'il ferait, avec le préfixe `[DRY RUN]`. Et même en réel, il n'achète rien pour revendre tant que tu n'as pas choisi tes raretés (`SNIPER_RESALE_RARITIES`). Les réglages par défaut sont volontairement prudents et n'ont pas été optimisés : à toi de trouver les tiens.

## Ce que fait le bot

| Worker | Rôle | Par défaut |
|---|---|---|
| [`sniper`](src/workers/auction_sniper.py) | Achète sous leur prix des cartes des raretés que tu choisis, pour les revendre ; mise aussi pour les collections | actif, sans revente |
| [`inventory`](src/workers/inventory_manager.py) | Revend les achats ; vend les doublons et défausse les cartes sans valeur si tu l'actives | actif (`DUPLICATES_SELL`, `DISCARD_ENABLED` coupés) |
| [`collection`](src/workers/collection.py) | Suit tes collections : jours de l'année, GIF animés, ou ta propre liste | dès que `COLLECTION_SETS` est rempli |
| [`themes`](src/workers/themes.py) | Range la collection par thème (Personne, Pays, Musique…) grâce à Wikidata | coupé (`THEMES_ENABLED`) |
| [`achievements`](src/workers/achievements.py) | Réclame les récompenses de succès, chaque soir à 22:50 | actif |
| [`wishes`](src/workers/wishes.py) | Achète les cartes que tu ajoutes toi-même à ta liste de souhaits du site, jusqu'à leur cote, et les étiquette | coupé (`WISH_MAX_PRICE`) |
| [`favorites`](src/workers/favorites.py) | Monte tes cartes en favori dans une rareté plus haute, jusqu'à L, au plus à leur cote ; le favori passe au nouvel exemplaire | coupé (`FAVORITES_UPGRADE`) |
| [`trades`](src/workers/trade_watch.py) | Évalue les échanges qu'on te propose et suggère une contre-offre ; ne répond jamais à ta place | actif |
| [`friends`](src/workers/friend_watch.py) | Annonce les cartes de ta liste de souhaits que possèdent tes amis, dans une rareté qui t'avance ; l'échange se propose sur le site | coupé (`FRIENDS_CHECK_HOURS`) |
| [`shiny`](src/workers/shiny.py) | Relit les enchères shiny finies et dépose leur prix final sur le serveur de prix partagés | dès que `SHARED_PRICES_URL` et `SHARED_PRICES_TOKEN` sont remplis |
| [`value_scan`](src/workers/value_scan.py) | Cote toute la collection toutes les 12 h, pour la défausse des derniers exemplaires | actif |
| [`account_value`](src/workers/account_value.py) | Calcule la valeur du compte (`/compte valeur`) toutes les 6 h | actif |
| [`guard`](src/workers/profile_guard.py) | Relit ton profil et arrête tout le bot à la première sanction du site ; prévient quand tes paquets sont pleins | actif dès que la clé publique du site est trouvée |

Les règles détaillées (estimation des prix, mises, remises en vente…) sont dans [docs/FONCTIONNEMENT.md](docs/FONCTIONNEMENT.md).

## Ce qu'il ne fait pas

- **Il ne passe pas la vérification anti-bot.** Le site la redemande environ toutes les 9 à 10 mises acceptées. C'est à toi de la faire dans ton navigateur : le bot te prévient sur Discord et attend, et ses mises restent bloquées tant qu'elle n'est pas faite. Compte donc sur plusieurs interventions par jour si tu veux qu'il achète régulièrement.
- **Il n'ouvre pas de paquets** et ne répond pas aux échanges.
- **Il ne garantit aucun gain.** Une carte achetée peut rester invendue et immobiliser ton capital ([détail](docs/FONCTIONNEMENT.md#positions--revendre)).

## Installer

Il te faut une machine allumée en permanence avec [Docker](https://docs.docker.com/engine/install/) (un petit serveur Linux suffit), un serveur Discord et un compte WikiMasters.

```bash
git clone https://github.com/MaKSiiMe/WikiMastered.git
cd WikiMastered
./installer.sh
```

Le script te demande trois choses, en t'expliquant où les trouver : le cookie et le user-agent de ta session WikiMasters, puis l'URL d'un webhook Discord. Il lance ensuite le bot **en simulation** et vérifie que la session fonctionne. Discord affiche alors « [DRY RUN] Bot démarré ».

Ensuite, [choisis ce que le bot doit faire](docs/INSTALLATION.md#5-choisir-les-réglages) puis [passe en réel](docs/INSTALLATION.md#6-passer-en-réel). Le [guide d'installation](docs/INSTALLATION.md) détaille chaque étape, l'installation à la main ou avec Portainer, les commandes Discord et le dépannage.

## Documentation

| Page | Pour |
|---|---|
| [Installation](docs/INSTALLATION.md) | Installer, régler, passer en réel, entretenir, dépanner |
| [Réglages](docs/REGLAGES.md) | Tous les réglages, avec leur valeur par défaut |
| [Commandes](docs/COMMANDES.md) | Commandes Discord (`/compte bilan`, `/sniper demander`…), console, outils |
| [Fonctionnement](docs/FONCTIONNEMENT.md) | Comprendre comment le bot décide |
| [Développement](docs/DEVELOPPEMENT.md) | Lire ou modifier le code, lancer les tests |

## Quand intervenir

Le bot tourne seul. Une alerte 🔴 sur Discord signale les cas où il faut agir :

| Alerte | Quoi faire |
|---|---|
| Vérification anti-bot demandée | Faire une mise à la main dans le navigateur, puis `/verif-faite` ou le bouton **C'est fait** |
| Session expirée ou renouvellement refusé | [Donner une nouvelle session au bot](docs/INSTALLATION.md#session-perdue) |
| Bot arrêté par la garde | Une sanction du site a été détectée : [voir ici](docs/INSTALLATION.md#sanction-du-site) avant de relancer quoi que ce soit |

## Crédits

Les routes du site ne sont pas devinées : elles viennent du code des extensions communautaires [WikiMastersTools](https://github.com/qkerman/WikiMastersTools-kzfamily), [WikiRemastered](https://github.com/Lypningeuh/WikiRemastered), [wikimasters-plus](https://github.com/ThePommespanzer/wikimasters-plus), [wikimasters-farm](https://github.com/3d3n-pyc/wikimasters-farm), [wikimasters-bot](https://github.com/LockBlock-dev/wikimasters-bot), [wikimasters-cli](https://github.com/qpautrat/wikimasters-cli) et [Wikimasters-Toolbox](https://github.com/LeadOn/Wikimasters-Toolbox). L'idée de trouver la clé publique dans les scripts du site vient de [wmbot](https://github.com/AirKyzzZ/wikimasters-bot). Thèmes tirés de [Wikidata](https://www.wikidata.org), liste des GIF tirée de [Wikipédia](https://fr.wikipedia.org).

## Licence

[MIT](LICENSE), sans aucune garantie. La police DejaVu Sans garde [sa propre licence](src/assets/DejaVuSans-LICENSE.txt). La licence couvre ce code, pas son usage sur WikiMasters : les règles du site restent les siennes.
