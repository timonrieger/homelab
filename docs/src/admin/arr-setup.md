# arr (Filme und Serien)

`/srv/docker/arr/`: Radarr (Filme), Sonarr (Serien), Prowlarr (Indexer) und Bazarr (Untertitel). Sie laden über
qBittorrent und legen Hardlinks in `/srv/media/{movies,shows}` an.

## Nutzung

Titel in Radarr oder Sonarr hinzufügen, Profil wählen und suchen, automatisch oder interaktiv. Der Rest läuft von selbst:
Import, Umbenennen und Untertitel.

Mit `ARR_AUTO=false` wird nur geladen, was man selbst anstößt. Mit `ARR_AUTO=true` holen Radarr und Sonarr fehlende
Titel und Upgrades für alles, was überwacht ist. Das kann viele Downloads auf einmal auslösen.

## Konfiguration

`init` setzt die Einstellungen bei jedem Deploy über die APIs und übernimmt neue Ordner aus der
Bibliothek ohne Suche. Was `init` verwaltet, überschreibt der nächste Lauf auch nach einer Änderung in der Oberfläche.
Von Hand: `docker compose run --rm init`.

## Berechtigungen

Radarr, Sonarr und Bazarr laufen als `qbittorrent` mit Gruppe `family`, sonst sind keine Hardlinks auf die Downloads möglich.
Schreibrecht auf die Bibliothek gibt die ACL in `playbooks/setup-permissions.yaml`.
