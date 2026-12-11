# Filario — 1.0.0-beta.2

Nouvelle base autonome de gestion d'atelier d'impression 3D. Interface française, Python 3.12 (bibliothèque standard), SQLite et Docker Compose. Aucun service cloud obligatoire.

## Installation

```sh
git clone https://github.com/ItechLabFr/filario.git
cd filario
cp .env.example .env
# Modifier .env : mot de passe unique (12 caractères minimum).
# Optionnel : clé de signature de mises à jour (32 caractères minimum).
docker compose up -d --build
docker compose logs -f filario
```

Ouvrir http://localhost:8080. Le port est lié à localhost par défaut. Pour accès LAN, configurer FILARIO_BIND sur une IP LAN ou 0.0.0.0, et protéger l'accès au moyen d'un pare-feu. Pour publication Internet, utiliser un reverse proxy HTTPS, FILARIO_SECURE_COOKIE=1 et ne pas exposer directement le port HTTP. Le mot de passe est fourni par l'administrateur via l'environnement. Aucun identifiant par défaut.

## Fonctions de cette bêta

- Tableau de bord et historique.
- Bobines : création, modification, suppression, poids, prix, couleur, localisation.
- Imprimantes : inventaire et interrogation à la demande de l'état OctoPrint ou Moonraker. URL et clé API configurables.
- Bibliothèque STL/OBJ/3MF/G-code (20 Mio par fichier).
- File de production manuelle, réservation de filament, déduction lors de la validation, échecs et annulation.
- Maintenance, catalogue de produits finis, commandes manuelles avec réservation et restitution du stock.
- Authentification administrateur, sessions, protection CSRF, sauvegarde SQLite téléchargeable.
- Mise à jour ZIP signée et retour au code précédent.

Le pilotage matériel, la détection IA, Bambu/AMS, le slicer, QR/NFC, les intégrations commerciales, la gestion multi-utilisateurs et les applications mobiles ne sont pas inclus. Les états des tâches sont manuels et indépendants de l'état physique des machines. Les connecteurs de lecture sont à valider sur matériel réel. La consommation réelle des échecs doit être ajustée manuellement.

## Mises à jour depuis le site

Les mises à jour applicatives autonomes contiennent app.py et manifest.json. Augmenter VERSION dans app.py, exécuter les tests, puis générer le ZIP sur un poste de confiance :

```sh
python app.py --self-test
# Définir FILARIO_UPDATE_KEY avec la même valeur secrète que le serveur.
python make_update.py --output filario-update.zip
```

Dans Administration, importer le ZIP. Filario vérifie la signature HMAC-SHA256, la version, les fichiers autorisés et exécute l'autotest en base temporaire. La base est sauvegardée avant remplacement atomique du code. Le processus redémarre sans socket Docker. Le code précédent est disponible pour retour arrière. Une mise à jour est du code de confiance : ne partager la clé avec personne, ne jamais accepter de ZIP d'un tiers non vérifié.

Les modifications de l'image Docker, des dépendances ou de l'infrastructure nécessitent un déploiement Docker classique. Le retour arrière restaure le code uniquement, pas la base : les évolutions futures doivent garder les migrations compatibles. En cas de code incapable de démarrer, arrêter le service, supprimer ou restaurer /data/release/current.py dans le volume avec un conteneur de maintenance, puis redémarrer. Faire une sauvegarde externe avant chaque mise à jour. La sauvegarde contient des informations sensibles ; la protéger.

## Tests

```sh
python app.py --self-test
docker compose build
docker compose up -d
curl http://localhost:8080/health
```

L'autotest vérifie les transactions de stock, le cycle de production, la commande/annulation, le rendu des pages et la signature ZIP. Le déploiement et les connecteurs doivent être validés dans l'environnement cible avant utilisation réelle.

## Données

Le volume nommé filario_data conserve la base et les versions installées. Ne pas utiliser docker compose down -v sauf volonté explicite de supprimer les données. Un nouveau build Docker ne remplace pas automatiquement un code installé par ZIP : le fichier persistant current.py est prioritaire.

## Interface beta.2

Thème clair, navigation structurée, cartes de parc et de bobines, recherche et filtres serveur. Les états des cartes sont issus du suivi manuel; aucune télémétrie fictive. Les données existantes sont compatibles.
