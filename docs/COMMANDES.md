# Commandes

- [Discord](#discord) : à taper dans ton serveur, ou `/menu` en boutons
- [Console](#console) : dans le conteneur
- [Outils](#outils) : sur ton poste

## Discord

Ces commandes demandent un bot Discord ([installation](INSTALLATION.md#activer-les-commandes)). Le bot ne répond qu'à `DISCORD_OWNER_ID`. Entre crochets : paramètres facultatifs.

Chaque commande s'écrit `/groupe action` : tape `/sniper` et Discord propose les actions du groupe. Pour ne rien retenir, `/menu` ouvre les mêmes commandes en boutons.

| Commande | Effet |
|---|---|
| `/menu` | Toutes les commandes en boutons : un bouton par groupe, puis par commande ; un formulaire et des listes demandent les paramètres, puis la commande part comme si tu l'avais tapée |
| `/verif-faite` | Vérification anti-bot faite dans le navigateur : la prochaine mise part tout de suite pour la tester |

### 🤖 /bot

Santé du bot, pauses, sauvegarde.

| Commande | Effet |
|---|---|
| `/bot etat` | Santé du bot : session, vérification anti-bot, routes du site en pause, chaque worker. Boutons : vérification faite, pause ou reprise du sniper, actualiser |
| `/bot pause [quoi] [duree]` | Met en pause `sniper` (par défaut), `ventes` (reventes comprises), `cotes` ou `tout` (sauf la garde). 1 h par défaut, ou 30 min, 2 h, 6 h, jusqu'à `/bot reprise`. Tient après un redémarrage |
| `/bot reprise [quoi]` | Reprend ce qui est en pause (tout, par défaut) |
| `/bot sauvegarde` | Sauvegarde la base maintenant ([restauration](INSTALLATION.md#sauvegardes)) |

### 💰 /compte

Résultats et valeur du compte.

| Commande | Effet |
|---|---|
| `/compte bilan` | Le bilan du jour, sans attendre 23:00 |
| `/compte solde` | Solde, capital dans les positions, total |
| `/compte valeur` | Valeur du compte : solde, cartes possédées (estimation du bot), cartes en vente (prix de départ) et mises en tête ; évolution depuis la veille, collection par rareté, cartes les plus chères. Boutons : 📈 courbe de la valeur, 🔄 recompter la collection |
| `/compte roi [jours]` | Bénéfice et ROI des reventes, jour par jour (7 jours par défaut), avec un graphique |

### 🎯 /sniper

Enchères du sniper et cartes que tu lui demandes.

| Commande | Effet |
|---|---|
| `/sniper recap [heures]` | Récap des enchères misées |
| `/sniper demander <titre> <prix_max> [rarete] [shiny] [nombre] [budget]` | Demander une carte au sniper : mise au minimum jusqu'à `prix_max`, gardée, pas revendue. `shiny` : seulement un exemplaire shiny. Confirmée par un bouton |
| `/sniper demandes` | Voir les cartes demandées |
| `/sniper annuler <titre>` | Ne plus demander une carte |
| `/sniper opportunites` | Les ventes que le sniper surveille et son plafond pour chacune |

Une carte demandée par `/sniper demander` est cherchée par son titre, comme une carte de collection, passe en priorité dans la fenêtre de mise et ignore `SNIPER_MAX_BID`. Gagnée, elle n'est plus demandée. Avec `SIMULATE=collection`, la mise est simulée.

Plusieurs exemplaires : `nombre` (ou `0` pour tous, avec un `budget` obligatoire). La demande reste jusqu'au nombre voulu ou au budget dépensé, une vente à la fois (deux ventes qui finissent au même moment : une seule est misée). La carte est alors gardée, exemplaires déjà possédés compris ; `/cartes liberer` avant de la revendre. Chaque mise compte dans le quota de la vérification anti-bot.

### 🏷️ /vente

Reventes du bot et ventes à la main.

| Commande | Effet |
|---|---|
| `/vente positions` | Cartes achetées pour la revente, et où en est leur vente |
| `/vente en-cours` | Ventes programmées et en cours |
| `/vente vendre <carte> <prix> [rarete]` | Vendre ton exemplaire le plus récent (hors favori, shiny, gardé) à ce prix, à la première place libre, avant les autres ventes. Confirmée par un bouton |

### 📈 /marche

Prix observés sur le marché (demandent une revente active, `SNIPER_RESALE_RARITIES`).

| Commande | Effet |
|---|---|
| `/marche prix <titre> [shiny]` | Ventes observées, estimation du bot, ventes en cours, et la mise conseillée pour acheter et revendre : la plus petite dont la relance minimale (+10 %) atteint la revente, avec le bénéfice |
| `/marche top [nombre] [shiny]` | Les 10, 25 ou 50 cartes les plus chères en moyenne sur les ventes observées des 7 derniers jours (au moins 3 ventes), avec la mise conseillée |
| `/marche shiny [tri] [prix_max] [nombre] [rentables]` | Les shiny en vente vus par le sniper, avec mise minimale, cote et fin, sans requête au site. 💰 : revente rentable d'après la cote, avec son plafond. Un menu sous le message demande ces cartes au sniper, plafond modifiable |

### 🃏 /cartes

Tes cartes : fiche, cartes gardées, doublons, défausse.

| Commande | Effet |
|---|---|
| `/cartes fiche <carte>` | Tes exemplaires, les ventes observées, ce que le bot en fait. Boutons : garder, vendre, demander au sniper |
| `/cartes garder <carte> [rarete]` | Ne jamais vendre ni défausser cette carte ; arrête sa revente si le bot la revendait |
| `/cartes gardees` | Voir les cartes gardées |
| `/cartes liberer <carte>` | Ne plus garder une carte |
| `/cartes doublons [etat]` | Voir, activer ou désactiver la vente automatique des doublons. Coupée, les doublons programmés sont annulés |
| `/cartes defausse [etat]` | Voir, activer ou désactiver la défausse automatique. Coupée, le worker `value_scan` (cotes), qui ne sert qu'à elle, est mis en pause. Les reventes continuent |

### 📚 /collection

Collections, liste de souhaits, amis.

| Commande | Effet |
|---|---|
| `/collection avancement` | Avancement des collections, cartes manquantes |
| `/collection souhaits` | Cartes de ta liste de souhaits suivies par le sniper (`WISH_MAX_PRICE`), la rareté que tu possèdes et le plafond de chaque rareté encore à prendre |
| `/collection plafond [wb_max]` | Voir ou changer la mise maximale d'une carte de collection manquante, sans redéployer |
| `/collection joueur <pseudo> [etiquette]` | Collection publique d'un joueur (une de ses étiquettes au choix), comparée à la liste des GIF |
| `/collection amis [pseudo] [actualiser]` | Les cartes de ta liste de souhaits que possèdent tes amis, dans une rareté qui t'avance (toute rareté pour une carte de collection manquante, au-dessus de ton meilleur exemplaire pour une carte souhaitée ou un favori), avec les raretés de chacun, classés par nombre de cartes (liste reprise pendant 1 h, sauf avec `actualiser`). Avec `pseudo` : valeur de chaque carte, doublons, favorites, et l'offre équilibrée pour ses doublons. Rien n'est envoyé à tes amis : l'échange se propose sur le site. `FRIENDS_CHECK_HOURS` l'annonce tout seul |

### 🏆 /profil

Vitrines et tags du profil.

| Commande | Effet |
|---|---|
| `/profil vitrines` | Tes vitrines du profil : nom, disposition, cartes |
| `/profil vitrine <numero> <disposition> <cartes> [nom] [legendes]` | Remplir une vitrine : `cartes` = titres exacts dans l'ordre, séparés par des `;`. Le bot prend ton meilleur exemplaire de chaque carte (plus haute rareté, shiny d'abord). Ligne du temps : une date par carte dans `legendes`. Remplace la vitrine de ce numéro ; confirmée par un bouton |
| `/profil tags [creer] [harmoniser]` | Tes tags du site avec leur couleur, ceux que le bot pose mais qui manquent, et ceux dont l'émoji ou la couleur diffère de `config/themes.yaml`. `creer` : crée les manquants ; `harmoniser` : applique l'émoji et la couleur du fichier (sans émoji dans le fichier, celui du site est gardé ; un tag absent du fichier n'est jamais touché). Confirmée par un bouton |

### 🤝 /echanges

Échanges entre joueurs.

| Commande | Effet |
|---|---|
| `/echanges evaluer <je_donne> <je_recois> […]` | Un échange envisagé est-il équitable ? Jusqu'à 3 cartes et des WB de chaque côté (« Titre », « Titre (L) », « Titre ✨ »). Valeur de chaque carte, ventes par semaine, verdict et, s'il est défavorable, la contre-offre à envoyer |
| `/echanges bilan [jours]` | Rendement de tes échanges vus par le bot : valeur donnée et reçue, échange par échange, et total des échanges conclus (30 jours par défaut) |

### Boutons sur les messages

Le bot n'envoie jamais de message privé : tout arrive dans les salons des webhooks. Avec le bot Discord connecté, certains messages portent des boutons, qui marchent encore après un redémarrage :

| Message | Boutons |
|---|---|
| Vérification anti-bot demandée (rappel toutes les heures, plus après **C'est fait** ; nouvelle alerte si la mise suivante est encore refusée), avec la vente à miser à la main et le montant | **C'est fait** (réponse visible de toi seul) ; quand une mise repasse, l'alerte passe au vert, sans nouvelle mention |
| Revente sans acheteur | **Changer le prix**, **Garder** (tant que la remise en vente n'est pas publiée) |
| Position invendue, Vente sans acheteur | **Remettre en vente…** |

## Console

À lancer dans le conteneur : `docker compose exec wikimastered <commande>`, ou la console de Portainer. Sauf mention contraire, ces commandes ne font que lire. Liste complète : `python -m src.main --help`.

**Vérifier**

| Commande | Effet |
|---|---|
| `python -m src.main check` | Session, joueur, solde |
| `python -m src.main inspect [--out DOSSIER]` | Capture les vraies réponses du site et les compare aux modèles du code |
| `python -m src.main profile` | Profil lu sur le site : solde, paquets, pity… |

**Résultats**

| Commande | Effet |
|---|---|
| `python -m src.main report` | Envoie le bilan du jour sur Discord |
| `python -m src.main roi [--days 7]` | Bénéfice et ROI des reventes, jour par jour |
| `python -m src.main sniper-report [--hours 24] [--summary] [--breakdown]` | Toutes les enchères misées ; `--breakdown` : taux de victoire par critère |
| `python -m src.main journal [--since 6h] [--ev stats,enchere] [--events]` | Lignes JSON du journal détaillé (`90m`, `6h`, `2j`) |

**Marché et prix**

| Commande | Effet |
|---|---|
| `python -m src.main prices "Titre exact" [--shiny]` | Ventes observées d'une carte, estimation du bot, ventes en cours |
| `python -m src.main market [--pages 4] [--sort ending_soon] [--rarity UR]` | Où sont les fins imminentes dans le marché |
| `python -m src.main hours [--rarity UR,L]` | À quelle heure de fin les enchères se vendent le mieux |
| `python -m src.main gifs` | Les cartes GIF se vendent-elles mieux ? |
| `python -m src.main sniper-backtest [--days 7] [--capital 20000] [--resale 1] [--rarity L]` | Autres réglages rejoués sur les ventes observées, sans requête au site |
| `python -m src.main sniper-value [--days 7]` | Ce que rapporte une mise selon sa valeur, seuil par seuil, pour choisir `SNIPER_MIN_BID_VALUE` ; sans requête au site |

**Collection et inventaire**

| Commande | Effet |
|---|---|
| `python -m src.main collection` | Cartes possédées et manquantes |
| `python -m src.main themes` | Thèmes de toute la collection, cartes sans thème, étiquettes à créer, sans rien écrire |
| `python -m src.main inventory scan` | Ce qui serait vendu ou défaussé |
| `python -m src.main inventory report [--lookups N]` | Toute la collection cotée, détail dans `data/inventaire-<date>.csv` |
| `python -m src.main inventory list --apply` | **Écrit** : programme la vente des doublons (simulé si `DRY_RUN=true`) |
| `python -m src.main inventory discard --apply` | **Écrit** : défausse (simulée si `DRY_RUN=true`) |
| `python -m src.main reset-simulation [--apply]` | Compte les mises et ventes simulées ; **avec `--apply`, les efface** de la base |

## Outils

À lancer sur un poste, hors du conteneur, avec les dépendances de [développement](DEVELOPPEMENT.md#lancer-les-tests).

| Commande | Effet |
|---|---|
| `python -m src.tools.parse_curl [--name ROUTE --write] [--env] [--hot] < requete.curl` | Importe une requête copiée depuis les DevTools (« Copier comme cURL (bash) ») : corrige une route dans `config/endpoints.local.yaml`, met à jour `.env` (`--env`) ou dépose le cookie à chaud (`--hot`) |
| `python -m src.tools.browser_login [--record]` | Ouvre un navigateur (Playwright, poste avec écran) où tu te connectes toi-même, puis écrit le cookie dans `data/session_cookie.txt`. `--record` : enregistre aussi les appels `/api/` dans `data/inspect/capture/` |
| `python -m src.tools.site_map [--import-cookie FICHIER] [--headed]` | Après une mise à jour du site : ouvre ses pages avec une session prise une fois dans ton navigateur (`document.cookie`, voir l'aide de l'outil ; Cloudflare refuse la connexion dans un navigateur piloté) (lecture seule, sans clic) et écrit dans `data/site-map/` la carte du site (pages, appels et forme des réponses, routes, tables et canaux trouvés dans le JS) et ce qui a changé depuis la carte précédente |
| `python -m src.tools.gif_list` | Régénère `config/animated_gifs.txt` depuis Wikipédia (aucune requête au site du jeu) |

`browser_login` et `site_map` demandent en plus `pip install -r requirements-tools.txt && playwright install chromium`.
