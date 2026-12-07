# fioulmarket-notifier

Surveille les créneaux de livraison de fioul sur [fioulmarket.fr](https://www.fioulmarket.fr) pour une commune donnée, et envoie un **SMS (API Free Mobile)** dès qu'un créneau se libère, à n'importe quelle date du calendrier (y compris les jours cachés derrière « Jour suivant »).

Le script tourne toutes les 10 minutes sur GitHub Actions : pas besoin d'ordinateur allumé.

## Comment ça marche

Le script refait les mêmes appels que le site, en HTTP simple :

1. `POST /commande/individuel/etape-1` avec le code postal ;
2. `POST /commande/set-command-session` avec volume, produit et code INSEE de la commune → calendrier HTML (cases `open` / `closed`) ;
3. `GET /commande/panier/recapitulatif/1` → prix au litre et total.

Un SMS est envoyé seulement pour les **nouveaux** créneaux (mémorisés dans `state.json`). Si le script échoue 3 fois d'affilée (site modifié, panne…), un SMS d'alerte est envoyé (au plus une fois par jour).

## Historique — `history.csv`

Chaque passage ajoute une ligne à `history.csv` (commitée automatiquement dans le dépôt par le workflow) : date/heure (Paris), statut, prix au litre, total, nombre et liste des créneaux ouverts, SMS envoyé ou non, erreur éventuelle. Séparateur `;` : le fichier s'ouvre directement dans Excel.

## Configuration — `config.json`

| Clé | Rôle |
|---|---|
| `postalCode` / `townInsee` / `townName` | commune de livraison (code INSEE tel qu'utilisé par le site) |
| `volumeLiters` | volume en litres (minimum 500) |
| `product` | `1` = ordinaire, `2` = qualité supérieure |
| `maxPricePerLiter` | `null` = toujours alerter ; ex. `1.40` = alerter seulement si le prix TTC/L est ≤ 1,40 € |
| `maxSlotsInSms` | nombre max de créneaux listés dans le SMS |

## Mise en place

1. **Free Mobile** : espace abonné → *Mes options* → activer **Notifications par SMS**. Noter l'identifiant et la clé d'identification.
2. **GitHub** : dépôt → *Settings* → *Secrets and variables* → *Actions* → *New repository secret* :
   - `FREE_SMS_USER` = identifiant Free
   - `FREE_SMS_PASS` = clé d'identification
3. Onglet **Actions** → *Surveillance fioul* → **Run workflow** :
   - cocher **« Envoyer seulement un SMS de test »** pour vérifier que les SMS arrivent ;
   - décocher pour un vrai passage de surveillance. Ensuite il tourne tout seul.

## En local

```powershell
python fioul_watch.py --dry-run    # affiche le SMS sans l'envoyer
python fioul_watch.py --test-sms   # vérifie les identifiants Free (variables FREE_SMS_USER / FREE_SMS_PASS)
```

## À savoir

- Le dépôt doit rester **public** : minutes GitHub Actions illimitées. En privé, un passage toutes les 10 min (≈ 4 460 min/mois) dépasserait le quota gratuit de 2 000 min ; repasser alors à 30 min (`7,37 * * * *`).
- La pause automatique des workflows planifiés après 60 jours sans activité ne s'applique pas ici : l'historique crée un commit à chaque passage.
- Les créneaux « devis » ont un prix ajusté 2 jours avant la livraison ; les autres sont à prix définitif. Le SMS précise lequel.
