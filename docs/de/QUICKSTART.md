# Tuxbox-OS Quickstart (detailliert)

Optionaler WebDAV-Support ist als separates Paket verfügbar: [davfs2 einrichten](DAVFS2.md).

English: [../QUICKSTART.md](../QUICKSTART.md)

Diese Anleitung führt dich zum ersten erfolgreichen Build mit sicheren
Standardeinstellungen.
Wenn du den kürzesten Weg willst, starte in [../../README.de.md](../../README.de.md)
und komm für Details hierher zurück.

Wichtige Begriffe in dieser Seite erklärt das
[Glossar](GLOSSARY.md) (zum Beispiel:
[Submodule](GLOSSARY.md#submodule),
[Pinning](GLOSSARY.md#pinning),
[MACHINE](GLOSSARY.md#machine),
[MACHINEBUILD](GLOSSARY.md#machinebuild)).

## 1. Host-Voraussetzungen

Unterstützte Host-Systeme:

- Debian 11/12/13
- Ubuntu 20.04/22.04 LTS
- LMDE 7 (Linux Mint Debian Edition, auf Trixie basierend)

Mindestens benötigte Tools:

- `bash`, `git`, `python3`
- Build-Toolchain-Pakete aus dem nächsten Abschnitt

## 2. Abhängigkeiten installieren

### Debian/Ubuntu

```bash
sudo apt update
sudo apt install -y gawk wget git diffstat unzip texinfo \
  gcc g++ build-essential chrpath socat cpio python3 python3-pip \
  python3-pexpect xz-utils debianutils iputils-ping python3-git \
  python3-jinja2 python3-subunit zstd lz4 file locales libacl1 curl \
  luajit
```

Für 32-Bit-Targets auf einem 64-Bit-Host (zum Beispiel `armhf`-Maschinen wie
HD60/HD61):

```bash
sudo apt install -y gcc-multilib g++-multilib libc6-dev-i386
```

`make check` prüft das mit einem echten `gcc -m32`- und `g++ -m32`-Compiletest.

Optionale, aber empfohlene Locale-Prüfung:

```bash
locale | grep -E 'LANG=|LC_ALL='
```

Wenn nötig:

```bash
sudo dpkg-reconfigure locales
```

## 3. Quellen klonen und vorbereiten

Frischer Clone (empfohlen):

```bash
git clone --recurse-submodules https://github.com/tuxbox-neutrino/build-environment.git
cd build-environment
```

Wenn du bereits ohne Submodule geklont hast:

```bash
git submodule update --init --recursive
```

Wenn du Zugriff auf private GitHub-Submodule hast und SSH statt HTTPS nutzen willst:

```bash
git config --global url."git@github.com:".insteadOf "https://github.com/"
```

Die älteren STB-Flash-, Backup-, Restore- und Image-Move-Plugins bleiben bis
zur Neutrino-Flashmanager-Integration als optionale Pakete verfügbar und
gehören nicht mehr zum Standard-Image-Inhalt. Die Einstellungssicherung für
künftige Flash-Abläufe läuft über Neutrinos `backup.sh` und
`/etc/neutrino/config/tobackup.conf`. `etckeeper` bleibt als optionales
Extra-/Feed-Paket verfügbar. Zum Standard-Laufzeitsatz gehört außerdem das
Neutrino-Plugin `mediathek`.

## 4. Host prüfen und sicher synchronisieren

```bash
make check
make update
```

Was `make update` macht:

- Zieht Änderungen im Top-Level-Repository ohne rekursiven Submodul-Fetch.
- Synchronisiert die Submodul-URLs aus `.gitmodules`.
- Setzt Submodule auf gepinnte Commits (sicher/reproduzierbar).

Warum das wichtig ist:

- Der Top-Level-Pull versucht nicht mehr mitten im Update rekursiv in
  Submodule zu wechseln. Dadurch werden kurzzeitige Pin-Änderungen von einem
  anderen Host robuster behandelt.
- Wenn `make update` trotzdem abbricht, steckt die Ursache meist noch in
  lokalen Commits oder uncommitted Änderungen innerhalb eines Submoduls. Der
  sichere Sync überschreibt diesen lokalen Zustand bewusst nicht.

## 5. Maschinenwerte wählen

Verfügbare Maschinen anzeigen:

```bash
make list-machines
```

Eine Maschine im Detail prüfen:

```bash
make machine-info MACHINE=hd51
```

Wenn deine Maschine ein spezielles `MACHINEBUILD` braucht, zeigt
`make machine-info` das an. Bei vielen Maschinen ist `MACHINEBUILD` gleich
`MACHINE`.

## 6. Erstes Image bauen

### Bewährte Starter-Beispiele

```bash
# GFutures HD51
make image MACHINE=hd51 MACHINEBUILD=mutant51

# GFutures HD60
make image MACHINE=hd60 MACHINEBUILD=mutant60

# Zgemma H7
make image MACHINE=zgemmah7 MACHINEBUILD=zgemmah7
```

Fastboot-Maschinen wie die HD60 installieren das reduzierte STB-Lua-
Laufzeitbündel standardmäßig ins Image. Dazu gehören `stb-startup`, `stb-log`
und `stb-shell`; ältere Flash-, Backup-, Restore- und Image-Move-Plugins
bleiben bis zur Neutrino-Flashmanager-Integration optional. Multiboot-
Plattformen mit STARTUP-Slotwechsel, etwa die HD51-Familie und H7, installieren
das einzelne Plugin `stb-startup` auch dann, wenn sie nicht über das
OE-A-Feature `fastboot` markiert sind. Alle Images installieren außerdem
`logoupdater` mit den benötigten Laufzeit-Helfern standardmäßig. Die
Standardlaufzeit enthält auch die yWeb-Helfer für OSD-Screenshots und AutoMount
(`grab`, `fbshot` und
`autofs`/`automount`).

Wenn du zuerst nur Konfiguration erzeugen willst:

```bash
make config MACHINE=hd51 MACHINEBUILD=mutant51
make show-config MACHINE=hd51
```

## 7. Build-Artefakte finden

Image-Artefakte liegen typischerweise hier:

- `builds/<machine>/tmp/deploy/images/<machine>/`

Beispiel:

```bash
ls -lah builds/hd51/tmp/deploy/images/hd51
```

Gemeinsame Config liegt unter `builds/conf`. Die generierte
`builds/<machine>/conf/local.conf` ist nur ein Machine-Einstieg. Globale
User-/Site-Einstellungen gehören nach `builds/conf/local.conf`; der Builder
legt diese Datei nur an, wenn sie fehlt, und überschreibt sie danach nicht mehr.
Reine Machine-Anpassungen gehören nach
`builds/<machine>/conf/local.conf.<machine>.inc`. Gemeinsame lokale Layer und
der zentrale Devtool-Workspace bleiben in
`builds/conf/bblayers.conf.user.inc`.

### Lizenztexte im Image

Images enthalten die Lizenztexte der Software, die sie mitbringen: ein
Verzeichnis je Rezept unter `/usr/share/licenses/` (bei einem H7-Image etwa
8 MiB). Jedes Rezept, das Pakete baut, baut für den Feed auch ein Paket
`<rezept>-lic`. Bekommt das Hauptpaket eines Rezepts einen
Debian-Bibliotheksnamen, folgt ihm sein Lizenzpaket, zum Beispiel `libc6-lic`
für `glibc`.

Ob ein Image die Texte enthält, zeigt die Zahl der Lizenzpakete in seinem
Manifest:

```bash
grep -c -- '-lic ' builds/hd51/tmp/deploy/images/hd51/tuxbox-image-hd51.manifest
```

`0` heißt, dass das Image keine Lizenzpakete enthält.

Um ohne sie zu bauen, diese Zeile in `builds/conf/local.conf` eintragen:

```conf
LICENSE_CREATE_PACKAGE = "0"
```

Images enthalten dann keine `-lic`-Pakete. Lizenzdateien, die ein Paket selbst
mitbringt, bleiben, zum Beispiel die der Firmware in `/lib/firmware/`. Der erste
Bau nach einer Änderung dieser Einstellung paketiert alle Rezepte neu und kann
so lange dauern wie ein vollständiger Bau, außer der Shared-State-Cache enthält
schon einen Bau mit derselben Einstellung. `-lic`-Pakete, die schon in
`builds/<machine>/tmp/deploy/ipk/` liegen, bleiben dort, bis ihr Rezept neu
paketiert wird, und `make feeds` nimmt sie mit den übrigen Paketen in den
Feed-Index auf.

## 8. Täglicher Workflow (sicher)

```bash
# Top-Level-Repo + gepinnte Submodule aktualisieren
make update

# Image bauen
make image MACHINE=hd51 MACHINEBUILD=mutant51

# Paket-Feeds bauen
make feeds MACHINE=hd51 MACHINEBUILD=mutant51

# Lokale Feed-URL anzeigen, die in neue Images geschrieben wird
make feed-server-url MACHINE=hd51

# Build-Artefakte löschen (Caches bleiben)
make clean
```

`make clean` löscht nur `builds/<machine>/tmp`; der gemeinsame sstate-Cache
bleibt erhalten. Inkrementelle Rebuilds sind dadurch schnell, allerdings kann
`tmp/deploy` aus dem sstate mit den ursprünglichen Build-Zeitstempeln neu
gefüllt werden – das sieht dann aus, als wäre ein altes Paket
wieder aufgetaucht. Für ein erzwungenes Neu-Bauen eines einzelnen Recipes den
sstate gezielt invalidieren:

```bash
make bb TARGET=neutrino BB_TASK=cleansstate
make image MACHINE=hd51 MACHINEBUILD=mutant51
```

Release-Builds (`DISTRO_TYPE=release`, die Vorgabe) leeren das
Arbeitsverzeichnis jedes Recipes unter `builds/<machine>/tmp/work`, sobald es
gebaut ist; seine Task-Logs (`temp`) bleiben. Dafür erbt die Tuxbox-Distro
`rm_work`, das hält `tmp` klein. `DISTRO_TYPE=development` behält alle
Arbeitsverzeichnisse; Kernel-Recipes, `base-files` und jedes Recipe, das aus
`EXTERNALSRC` gebaut wird, auch über `devtool`, behalten ihres in jedem Fall.
Muss ein geleertes Recipe erneut gebaut werden, beginnt es von vorn: es
entpackt, patcht und konfiguriert neu. Um das Arbeitsverzeichnis von Recipes
zu behalten, in die du nach dem Bau hineinschauen willst, trage sie in
`builds/conf/local.conf` ein:

```conf
RM_WORK_EXCLUDE += "neutrino libstb-hal"
```

Optionale Sync-Variante:

```bash
make sync SYNC_EXCLUDE="meta-coolstream meta-tuxbox-toolchain"
```

## 9. Lokaler IPK-Feed

Standardmäßig veröffentlichen `make image` und `make feeds` den erzeugten
IPK-Feed und starten einen statischen HTTP-Server unter `feed-server/`.

Default-Feed-URL:

```text
http://<host-ip>:33333/<MACHINE>/ipk
```

Das Image bekommt diese URL über `/etc/opkg/base-feeds.conf`. Eine frisch
geflashte Box kann die Pakete damit direkt nutzen:

```bash
opkg update
opkg install <paket>
```

Nützliche Host-Kommandos:

```bash
make feed-server-url MACHINE=hd60
make feed-server-urls
make feed-server-start-all
make feed-server-status
make feed-server-stop
```

`lighttpd` ist optional. Wenn er nicht installiert ist, nutzt der Builder
`python3 -m http.server`. Öffne Port `33333/tcp` in der Host-Firewall, wenn
die Box den Feed aus dem LAN erreichen soll.

Für öffentliche Feeds überschreibst du die Feed-URL in
`builds/conf/local.conf`:

```conf
IPK_FEED_SERVER = "http://feeds.example.org/tuxbox/${MACHINE}/ipk"
```

Bei Bedarf deaktivierst du den automatischen lokalen Feed-Default so:

```bash
make image MACHINE=hd60 LOCAL_FEED=0
```

Veröffentlichte Images nutzen einen anderen Feed. Das Release-Werkzeug
`automation/tuxbox-release` veröffentlicht je Versionslinie einen
durchgehenden Paketfeed per HTTPS unter
`<TUXBOX_FEED_BASE_URL>/<linie>/<MACHINE>` und trägt diese URL in seine
Images ein; die Boxen der Linie halten sich daraus aktuell. Wie die Linie
funktioniert, ihre Einstellungen und die Befehle für den Betrieb:
[Paketfeed einer Versionslinie](PACKAGE_FEED.md).

## 10. Lokaler Image-Server Für Online Flash

Der IPK-Feed auf Port `33333` ist für Pakete. Online Flash nutzt Image-Dateien,
`manifest.json` und den PHP-Service aus `online-update`. Für einen lokalen Test
reichen diese Befehle:

```bash
make image MACHINE=h7 MACHINEBUILD=zgemmah7
make image-server-start MACHINE=h7 MACHINEBUILD=zgemmah7
make image-server-url MACHINE=h7 MACHINEBUILD=zgemmah7
```

`make image-server-start` staged zuerst das letzte Image nach `portal-feed/`
und startet danach den PHP-Service auf Port `33334`. Dabei läuft der echte
`/feed/...` Handler. Dadurch werden Manifest-Auflösung, Service-Key-Logik und
Range-Downloads so getestet, wie Neutrino sie später nutzt.

Bei neuen lokalen Builds schreibt `make config`/`make image` die lokale
Image-Basis-URL nach `builds/<machine>/conf/local-image-server.inc`. Das
erzeugte `/etc/image-version` enthält dadurch standardmäßig die passende
Update-URL `http://<host-ip>:33334/feed/...`.

`make image-server-url` zeigt die effektiven Neutrino-Werte und ist nützlich
zur Kontrolle älterer Images oder für manuelle Fallback-Einstellungen:

```text
image_update_url=http://<host-ip>:33334/feed/release/zgemmah7
image_manifest_file=manifest.json
image_service_key=<generierter Key>
```

Der Service-Key wird einmal erzeugt und in `image-server/service-key`
abgelegt (`make image-server-key` zeigt ihn, `make image-server-key KEY=…`
setzt einen eigenen). `make config` bakt denselben Wert in neue Images und
der lokale Server akzeptiert ihn als Opt-in-Local-Service-Key — beide Seiten
bleiben automatisch gepaart. Eine `TUXBOX_SERVICE_KEY`-Zuweisung in deinen
Conf-Dateien gewinnt; der Builder folgt ihr. Der alte Beispielwert
`LOCAL_SERVICE_KEY` und X-only-Platzhalter authentifizieren nie: Boxen mit
älteren Images senden genau diese Werte und bekommen 403 — entweder auf der
Box `image_service_key=<generierter Key>` in `/etc/image-version` setzen
(Neutrino liest die Datei bei jedem Start von „Online-Update" neu) oder nach
`make config` neu bauen.

Unterhalb des Einstellungsblocks gibt die Ausgabe zusätzlich eine Zeile
`admin webif: http://<host-ip>:33334/admin/` aus. Diese URL öffnest du im
Browser; sie ist nur für Betreiber und Diagnose gedacht — Neutrino liest sie
nicht und sie wird nicht für Manifest- oder ZIP-Downloads genutzt. Der erste
Login nutzt den Benutzer `admin` mit dem generierten Initialpasswort aus dem
Server-Log (bis zum erzwungenen ersten Wechsel auch in
`initial-admin-password` neben `users.json`);
`IMAGE_PORTAL_ADMIN_BOOTSTRAP_PASSWORD` pinnt es für lokale Setups. Der
Admin-Zustand liegt unter `image-server/run/admin/`; lösche
`image-server/run/admin/users.json`, um den Bootstrap neu zu starten.
Server-Logs liegen unter `image-server/logs/`.

Nützliche Befehle:

```bash
make image-server-stage MACHINE=h7 MACHINEBUILD=zgemmah7
make image-server-status
make image-server-stop
```

## 11. Optional: Toaster-Webfrontend (experimentell)

Diese Integration ist aktuell experimentell.

Nutze die separate Anleitung:

- [Toaster (Experimentell)](TOASTER_EXPERIMENTAL.md)

Für bestehende Builds kannst du dein aktuelles Build-Verzeichnis in Toaster
importieren:

```bash
make toaster-import-build
```

Defaults:
- `TOASTER_IMPORT_NAME=$(DISTRO)-build`
- `TOASTER_IMPORT_PATH=$(TOASTER_BUILD_DIR)`

## 12. Aktualisieren: Nutzer Vs Entwickler

### Für Nutzer: bei `make update` bleiben

`make update` checkt immer die **gepinnten Submodul-Commits** aus — eine
getestete, stabile Kombination. Zuerst wird das Top-Level-Repository
aktualisiert, danach wird der gepinnte Submodul-Stand explizit gesetzt. Das
ist robuster, wenn mehrere Hosts oder Arbeitsrechner zeitversetzt
synchronisieren. Dein Build ist reproduzierbar. Das ist der einzige
Update-Befehl, den du als Nutzer brauchst.

### Für Entwickler: `make update-upstream`

```bash
make update-upstream
```

Damit werden alle Submodule auf den **neuesten Commit** ihres Tracking-Branches
gezogen (z.B. `kirkstone` für Poky/meta-openembedded, `5.1` für OE-Alliance,
`master` für meta-neutrino/meta-tuxbox). Du bleibst auf dem gleichen
Yocto-Release, bekommst aber die neuesten Upstream-Patches.

**Warnung:** Das kann deinen Build brechen, weil die neue Kombination noch
nicht getestet wurde. Nutze das nur, wenn du testen und die Pins aktualisieren
willst.

Nach einem erfolgreichen Build den neuen Stand pinnen:

```bash
git add poky oe-alliance meta-openembedded meta-neutrino meta-tuxbox
git commit -m "chore (deps): pin submodules to latest tracked branches"
```

Allgemeine Pin-Policy:
- Während der aktiven Entwicklung darf lokal auf den aktuellen
  Upstream-Tracking-Ständen der aktiven Yocto-Linie gearbeitet werden.
- Die gespeicherten Pins werden erst aktualisiert, wenn ein validierter
  gemeinsamer Stand, ein Maintenance-Fixset oder ein Release-Kandidat
  vorliegt.
- Sobald ein Kirkstone-Release geschnitten ist, bleiben diese Pins stabil und
  werden nur noch über gezielte, validierte Maintenance-Updates bewegt.

Um jederzeit zum sicheren gepinnten Stand zurückzukehren:

```bash
make update
```

### Mitarbeit

Wenn du einen Bug findest oder eine Änderung vorschlagen möchtest:

- Erstelle ein [Issue](https://github.com/tuxbox-neutrino/build-environment/issues)
  um Probleme zu melden oder Verbesserungen vorzuschlagen.
- Reiche einen [Pull Request](https://github.com/tuxbox-neutrino/build-environment/pulls)
  für Code-Änderungen ein. Bitte teste deine Änderungen vorher.
- Schiebe keine ungetesteten Submodul-Pins auf `master`.

## 13. Fehlersuche (kurz)

### "No space left on device"

```bash
df -h
make clean
```

### Fehlendes Host-Paket oder Tool

```bash
make check
```

### Submodule-Zustand wirkt falsch

```bash
make update
```

Wenn das nicht reicht, prüfe direkt in den Submodulen auf lokale Commits oder
uncommitted Änderungen:

```bash
git submodule foreach --recursive 'git status --short --branch'
```

### basehash mismatch in `do_image_hdfastboot8gb`

```bash
bitbake hdf-toolbox-image -c cleanall
make image MACHINE=hdfastboot8gb MACHINEBUILD=hdfastboot8gb
```

### Webmin auf der Box nicht erreichbar (Port 10000)

Webmin ist nicht Teil des Images. Images mit systemd haben es in ihrem
Paket-Feed, du installierst es also nachträglich: in der Paketverwaltung von
Neutrino oder auf der Box.

Webmin bringt das Neutrino-Plugin `webmin-setup` mit. Es stellt Start,
Autostart und Port von Webmin in den Netzwerkeinstellungen von Neutrino ein.
Webmin läuft auch ohne das Plugin, du kannst es also allein entfernen; wer
Webmin entfernt, entfernt das Plugin mit. Die Paketverwaltung behandelt das
Plugin zusammen mit Webmin. Auf der Shell installieren die Images keine
empfohlenen Pakete, deshalb installiert ein kurzer Job das Plugin wenige
Sekunden nach dem Ende von `opkg install webmin`; sein Protokoll zeigt
`journalctl -u webmin-setup-install`.

```bash
opkg update
opkg install webmin
```

Beim Entfernen zählt opkg eine Empfehlung wie eine Abhängigkeit: Auf der Shell
entfernst du das Plugin allein mit `opkg remove --force-depends webmin-setup`.
Ein Update von Webmin bringt es nicht zurück. `opkg remove webmin` verweigert,
solange das Plugin installiert ist. Mit dem dabei vorgeschlagenen
`--force-depends` entfernt ein Job das Plugin wenige Sekunden später
(`journalctl -u webmin-setup-remove`). Entferne Webmin samt Plugin, danach die
übrig gebliebenen Module:

```bash
opkg remove --force-removal-of-dependent-packages --autoremove webmin
opkg-autoremove
```

Webmin wird **bewusst deaktiviert ausgeliefert**: Das Rezept setzt
`SYSTEMD_AUTO_ENABLE = "disable"`, daraus entsteht
`/lib/systemd/system-preset/98-webmin.preset` mit `disable webmin.service`.
Die Paketinstallation startet den Dienst also weder sofort noch aktiviert sie
ihn für den nächsten Boot — Port 10000 weist Verbindungen ab.

Auf der Box aktivieren:

```bash
systemctl enable --now webmin
netstat -tlnp | grep 10000
```

Danach `http://<box-ip>:10000` öffnen (QEMU-Images nutzen Port `10001`, siehe
[QEMU](QEMU.md#webmin)).

Das Paket bringt den Default-Login `admin` / `password` mit, und Webmin liefert
reines HTTP aus (`ssl=0`). Ändere das Passwort direkt nach dem Aktivieren:

```bash
/usr/libexec/webmin/changepass.pl /etc/webmin admin '<neues-passwort>'
systemctl restart webmin
```

Webmin und der Symlink von `systemctl enable` liegen auf dem Rootfs: Ein
Online-Update per opkg behält beide, ein vollständiges Image-Flash ersetzt das
Rootfs — danach muss Webmin erneut installiert und aktiviert werden.

## 14. Nächste sinnvolle Dokus

- [Layer und Submodule](SUBMODULES.md)
- [Architektur](ARCHITECTURE.md)
- [QEMU](QEMU.md)
- [Hardware-Integration](HARDWARE_INTEGRATION.md)
- [Image-Version-Vertrag](IMAGE_VERSION_CONTRACT.md)
- [Glossar](GLOSSARY.md)
- [Toaster (Experimentell)](TOASTER_EXPERIMENTAL.md)

Englische Dokus:

- [Quickstart (EN)](../QUICKSTART.md)
- [Submodules (EN)](../SUBMODULES.md)
- [Glossary (EN)](../GLOSSARY.md)
- [Toaster (EN, Experimental)](../TOASTER_EXPERIMENTAL.md)
