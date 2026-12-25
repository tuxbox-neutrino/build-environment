# Paketfeed einer Versionslinie

English: [../PACKAGE_FEED.md](../PACKAGE_FEED.md)

Veröffentlichte Tuxbox-OS-Images bekommen neue Software aus einem Paketfeed.
Der erste Teil dieser Seite ist für alle, die eine Box betreiben: wie Updates
dort ankommen. Der zweite Teil ist für dich, wenn du den Release-Build-Host
und den Feed-Server betreibst.

Für alle mit einer Box:

- [Die Versionslinie](#die-versionslinie)
- [Eine Box aktualisieren](#eine-box-aktualisieren)
- [Wie der Image-Inhalt dem Feed folgt](#wie-der-image-inhalt-dem-feed-folgt)

Für den Betrieb:

- [Einstellungen](#einstellungen)
- [Zwei Arten von Läufen](#zwei-arten-von-läufen)
- [Was ein Lauf mit dem Feed einer Maschine macht](#was-ein-lauf-mit-dem-feed-einer-maschine-macht)
- [Berichte und `status`](#berichte-und-status)
- [Der Wächter](#der-wächter)
- [Die vier Befehle](#die-vier-befehle)
- [Fälle, die dir begegnen](#fälle-die-dir-begegnen)
- [Die PR-Datenbank](#die-pr-datenbank)
- [Der Feed-Server](#der-feed-server)
- [Eine Linie beginnen](#eine-linie-beginnen)
- [Gut zu wissen](#gut-zu-wissen)

## Die Versionslinie

Eine *Versionslinie* ist eine Folge von Images und Paketen mit einem
gemeinsamen Kernel und einem gemeinsamen Paketfeed. Sie hat einen kurzen Namen
wie `4.0`. Jede Maschine hat in der Linie ihren eigenen Feed, zum Beispiel:

```text
https://feed.example.org/ipk/4.0/hd51/
```

Darunter liegen drei Verzeichnisse: `all` für Pakete, die auf jeder Box
laufen, eines für den CPU-Typ der Box und eines mit dem Namen der Maschine
(`hd51`).

Was das für deine Box heißt:

- Du flashst einmal ein Image der Linie. Danach hält sich die Box mit Paketen
  aus dem Feed aktuell. Neu flashen musst du nur für eine neue Linie, oder
  wenn du es willst.
- Das Monatsimage ist ein Abbild des Feeds. Eine Box, die du aktuell hältst,
  hat dieselben Pakete wie das neueste Image ihrer Linie.
- Der Kernel ist die Ausnahme: Er kommt nur mit einem geflashten Image auf die
  Box. Das Kernel-Paket zu installieren schreibt die Kernel-Partition nicht
  (auf hd51, hd60 und h7), und das Update überspringt Kernel-Pakete. Ein
  echter Kernel-Wechsel beginnt deshalb eine neue Linie.
- Eine Box mit einem Monatsimage von vor der Linie schaut in den Feed ihres
  Monats und bekommt aus der Linie nichts. Flashe sie einmal mit einem Image
  der Linie.

Welchen Feed deine Box nutzt, steht in `/etc/opkg/base-feeds.conf`. Eine Box
der Linie `4.0` hat dort Zeilen wie diese:

```text
src/gz	all	https://feed.example.org/ipk/4.0/hd51/all
src/gz	hd51	https://feed.example.org/ipk/4.0/hd51/hd51
```

Beginnen die URLs mit `http://` und steht an der Stelle der Linie ein Monat
wie `2026.11`, wurde die Box mit einem Monatsimage von vor der Linie geflasht.

## Eine Box aktualisieren

In Neutrinos *Paketverwaltung* (im Menü der Software-Aktualisierung) drückst
du die rote Taste *System aktualisieren*. In einer Shell auf der Box ist das
dasselbe wie `system-update`. Es

1. lädt die Paketlisten neu aus dem Feed;
2. aktualisiert zuerst `systemd`, `busybox` und `coreutils`, dann jedes andere
   Paket, das der Feed in einer neueren Version hat;
3. überspringt Kernel- und Kernel-Modul-Pakete (`kernel`, `kernel-*`,
   `kmod-*`) und jedes Paket, dessen Version im Feed niedriger ist als die
   installierte;
4. entfernt die Pakete, die das Image abgegeben hat (siehe die
   Entfernungsliste unten);
5. endet mit einer Statuszeile: `[OK]`, `[Warn]`, wenn einzelne Pakete
   fehlschlugen, oder `[Error]`, wenn das Update abbrach. Das Log ist
   `/tmp/opkg-upgrade.log`.

Zwei Dinge braucht die Box:

- **HTTPS und die richtige Uhrzeit.** `opkg` holt den Feed per HTTPS und
  prüft das Zertifikat des Servers. Ein Zertifikat gilt nur zwischen zwei
  Daten; geht die Uhr weit falsch, schlägt das Update fehl. Das Image bringt
  `chrony` mit, das die Uhr aus dem Netz stellt.
- **Keine empfohlenen Pakete.** Die Images werden ohne Pakete gebaut, die
  andere Pakete nur empfehlen, und das Update holt sie auch nicht nach.
  `/etc/opkg/opkg.conf` enthält `option no_install_recommends 1`, also bringt
  auch ein Paket, das du von Hand mit `opkg install` installierst, sie nicht
  mit. Willst du ein empfohlenes Paket, installiere es mit seinem Namen.

## Wie der Image-Inhalt dem Feed folgt

Das Image installiert seinen Inhalt über ein einziges Paket, das *Metapaket*
`tuxbox-image-content`. Es hängt von jedem Paket ab, das das Image auflistet
(`TUXBOX_IMAGE_CONTENT` in
`meta-tuxbox/recipes-distros/tuxbox/image/tuxbox-image-content.inc`). Kommt in
einem neueren Stand ein Paket auf diese Liste, erscheint das Metapaket in
einer höheren Version mit der neuen Abhängigkeit, und das Update installiert
das neue Paket. Ein Release-Bau hebt die Version des Metapakets von selbst an
(siehe [die PR-Datenbank](#die-pr-datenbank)).

Pakete, die das Image ohne Nachfolger verlassen, kommen auf die
*Entfernungsliste*: `TUXBOX_REMOVED_PACKAGES` in
`meta-tuxbox/recipes-distros/tuxbox/image/tuxbox-image-content.bb`. Das
Metapaket trägt die Liste als `/usr/share/tuxbox/removed-packages`, und das
Update entfernt jedes aufgeführte Paket, das eine Box noch hat.

- Lass einen Namen für die ganze Linie auf der Liste. Eine Box kann beliebig
  viele Feed-Stände überspringen und muss trotzdem erfahren, dass das Paket
  weg ist.
- Ein Paket, das ein anderes ersetzt, braucht keinen Eintrag: Sein Nachfolger
  nennt es in `RREPLACES` und `RCONFLICTS`.
- Die Begleiter eines aufgeführten Pakets aus demselben Rezept brauchen
  ebenfalls keinen Eintrag: Namen, die an den aufgeführten Namen `-dbg`,
  `-dev`, `-doc`, `-staticdev`, `-src`, `-ptest`, `-lic` oder `-locale-...`
  anhängen. Der Wächter lässt sie mit dem aufgeführten Paket gehen, wenn der
  zuletzt freigegebene Index für beide dasselbe Rezept nennt.
- Der Bau bricht ab, wenn die Liste ein Paket nennt, von dem
  `tuxbox-image-content` selbst abhängt.
- Ein veröffentlichtes Paket, das den Feed verlässt, ohne aufgeführt zu sein,
  hält der Wächter als `vanished` an (siehe [den Wächter](#der-wächter)).

## Einstellungen

Dieser Teil ist für den Betrieb. Das Release-Werkzeug
`automation/tuxbox-release` baut jede Maschine in einem Container und gibt
ihren Feed frei. Seine Meldungen, Mails und Issues sind deutsch, die meisten
ohne Umlaute geschrieben; diese Seite zitiert sie so, wie das Werkzeug sie
ausgibt. Die Beispiele rufen es als `tuxbox-release` auf, wie seine Issues.

Jeder Befehl liest seine Einstellungen aus `/etc/tuxbox-release.env`;
`--env <datei>` nennt eine andere Datei. Starte mit
[`automation/tuxbox-release.env.example`](../../automation/tuxbox-release.env.example):
Ihr Kopf beschreibt jeden Befehl. Die Datei enthält das GitHub-Token, deshalb
lehnt das Werkzeug sie ab, wenn andere sie lesen können (`chmod 0640`).

| Einstellung | Bedeutung |
|---|---|
| `TUXBOX_FEED_BASE_URL` | Öffentliche HTTPS-Basis des Feeds, wie die Boxen sie erreichen, etwa `https://feed.example.org/ipk`. Sie kommt in jedes Image; Linie und Maschine werden angehängt. Ein lokaler Hostname oder eine private Adresse wird abgelehnt. |
| `TUXBOX_FEED_DEST` | rsync-Ziel des Uploads, endet auf `:` oder `/`: `feed-host:` für ein Konto, das rrsync auf die Feed-Wurzel beschränkt, `feed-host:/srv/feed/` für einen normalen Login, `/srv/feed/` für einen lokalen Pfad. |
| `TUXBOX_FEED_LINE` | Name der Linie, etwa `4.0`: Buchstaben, Ziffern, `.`, `_` und `-`, beginnend mit Buchstabe oder Ziffer. Ein Monat wie `2026.12` wird abgelehnt. |
| `TUXBOX_PR_AUTHORITY` | Kurzer Name der PR-Datenbank, die die Pakete der Linie nummeriert, etwa `a1`. Bekommt einen neuen Wert, sobald die Datenbank ersetzt, zurückgesetzt oder zurückgespielt wird. |
| `TUXBOX_FEED_KEEP_DAYS` | Tage, die eine Paketdatei im Feed bleibt, nachdem kein Index sie mehr nennt (Standard `60`). |
| `TUXBOX_FEED_CHANGE_LIMIT` | Paketänderungen, die eine Veröffentlichung tragen darf, bevor der Wächter sie anhält (Standard `300`; `0` schaltet die Prüfung ab). |
| `TUXBOX_MIRRORS` | Shared-State-Caches anderer Hosts, als absolute Pfade. Nie eine Kopie des eigenen Caches dieses Hosts. |
| `TUXBOX_WORK_ROOT` | Enthält die Laufzustände, die Aufzeichnungen des Build-Hosts zu jedem Feed (den *Feed-Zustand*), die PR-Datenbank und angehaltene Feeds. |
| `TUXBOX_ARCHIVE_ROOT` | Nimmt die Sicherungen der PR-Datenbank auf und eine Kopie jedes Image-Laufs, der bis zum Release kam, auch eines Entwurfs: Images, Paketlisten und Auswertungen der Build-Logs. |
| `TUXBOX_REPO`, `GH_TOKEN` | Repository, das die Issues bekommt, und das Token dafür. |
| `TUXBOX_MAIL_TO` | Adresse der Lauf-Mails, verschickt mit `msmtp`. |

Die ersten vier sind für einen echten Lauf Pflicht; ohne sie bricht ein Lauf
ab, bevor er baut. `approve`, `renumber`, `feed-rollback` und `publish`
brauchen sie ebenso.

## Zwei Arten von Läufen

- `tuxbox-release run` ist der monatliche Image-Lauf. Er baut jede Maschine,
  gibt den Feed jeder Maschine frei und veröffentlicht dann ein GitHub-Release
  mit den Images der Maschinen, deren Feed online ist.
- `tuxbox-release run --packages-only` gibt die Feeds frei und veröffentlicht
  kein Image. Damit bringst du zwischen den Monatsläufen Korrekturen auf die
  Boxen. Er schickt nur dann eine Mail, wenn ein Feed sich änderte,
  angehalten wurde oder scheiterte oder sonst etwas schiefging.

`--dry-run` geht jede Phase durch, ohne zu bauen oder hochzuladen.
`--keep-draft` baut und lädt wirklich hoch, lässt das GitHub-Release aber als
Entwurf stehen; die Feeds gehen trotzdem online. Ein Release, das unter
demselben Tag schon veröffentlicht ist, bleibt, wie es ist; die Images des
Laufs liegen dann nur in `<work_root>/artifacts/<build id>/images/`.

Das Repository plant keine Läufe: Starte sie über einen Timer des Build-Hosts
oder von Hand. Läufe und die Befehle, die etwas ändern, arbeiten nacheinander:
Ein Lauf, der beginnt, während ein anderer oder ein solcher Befehl arbeitet,
baut nichts und schickt eine Mail (`Monatsbuild nicht gestartet`,
`Paketlauf nicht gestartet`). Starte ihn danach neu.

Eine einzelne gescheiterte Übertragung kostet einen Lauf nicht sein Ergebnis.
Das `git pull` am Anfang, alles, was der Lauf dem Feed-Server schickt oder ihn
fragt, jeder Schritt des GitHub-Releases und die Mail des Laufs werden
wiederholt, bevor sie als gescheitert gelten. Die Pausen wachsen von zehn
Sekunden auf zehn Minuten, zusammen knapp zwanzig Minuten; die Ausgabe des
Laufs nennt sie (`neuer Versuch in 10 s`). Ein Upload, der hängt, wird nach
einer Stunde aufgegeben, dann dauert es länger. Ein Release, das danach noch
offen ist, stellst du später ohne neuen Bau fertig, siehe
[`publish`](#publish-ein-release-fertigstellen-das-ein-lauf-offen-ließ). Die
Mail von `tuxbox-release deadman` wird genauso wiederholt.

Die Release-Notes zählen die Paketänderungen jeder Box gegen das neueste auf
GitHub veröffentlichte Release, das ein Image dieser Box trägt, nicht gegen
den letzten Lauf. Entwürfe und Vorabversionen zählen nicht, ebenso wenig das
Release, das der Lauf selbst veröffentlicht. Ein als Entwurf behaltener
Kandidat, den du später von Hand veröffentlichst, ist deshalb das, womit der
nächste Lauf mit neuem Tag vergleicht. Die Paketlisten dieses Releases liest
er aus der Kopie unter `TUXBOX_ARCHIVE_ROOT` oder, wenn sie dort fehlt, aus
`<work_root>/artifacts/<build id>/images/`. Kein Lauf entfernt die Images,
Manifeste und Paketlisten eines Image-Laufs; wenn du von Hand Platz schaffst,
behalte für das neueste Release jeder Box eine der beiden Stellen.

Ein Lauf zieht seinen Checkout, bevor er baut. Hat das einen neuen Stand der
Automatik selbst gebracht (Verzeichnis `automation`), endet der Lauf nach der
Aktualisierung und beginnt einmal neu, mit dem eben gezogenen Code; der erste
Anlauf zeigt in seinem Zustand `update: restart`. Starte Läufe mit dem Skript
aus dem Checkout unter `TUXBOX_WORK_ROOT`
(`<work_root>/build-environment/automation/tuxbox-release`), damit der
Neustart den neuen Code ausführt.

## Was ein Lauf mit dem Feed einer Maschine macht

Jeder Lauf hat eine Build-Kennung, einen UTC-Zeitstempel wie
`20261202T030000Z`. Ein Feed, den der Lauf veröffentlicht, wird die
*Generation* dieser Kennung: eine vollständige Kopie des Feeds der Maschine
auf dem Server. Für jede Maschine

1. baut der Lauf die Maschine; die Paketquellen des Images liegen unter
   `<TUXBOX_FEED_BASE_URL>/<linie>/<machine>`, und der PR-Dienst nummeriert
   die Pakete;
2. kopiert er die Pakete und ihre Indizes nach
   `<work_root>/artifacts/<build id>/feed/<machine>/`; sind alle Maschinen
   gebaut, sichert der Lauf die PR-Datenbank;
3. liest er `/etc/opkg/base-feeds.conf` aus dem Flash-Archiv des Images und
   lehnt die Maschine ab, wenn die Datei nicht genau den Feed der Linie nennt;
   ebenso, wenn die Update-Adresse des Images (`/etc/image-version`,
   `/etc/tuxbox/image-update.conf`) oder die eines `tuxbox-feed-config`-Pakets
   im Feed nicht die Release-Seite mit `manifest-<machine>.json` ist oder wenn
   das Image oder ein Paket `neutrino` oder `tuxbox-feed-config` den
   Schlüssel des Image-Servers des Build-Hosts enthält
   (`image-server/service-key`);
4. liest er, was die Linie ausliefert (ihre Indizes, `highwater.json` und
   `line.json`), und führt es mit den eigenen Aufzeichnungen des Build-Hosts
   zusammen; so vergleicht auch ein Host, der seine Aufzeichnungen verloren
   hat oder auf eine ältere Kopie zurückging, mit dem, was Boxen installiert
   haben können;
5. lässt er den Wächter den neuen Feed damit vergleichen; mit einem Befund
   wird der Feed *angehalten* (`held`): Er bleibt liegen, und der Lauf
   eröffnet ein Issue;
6. lässt er die Linie in Ruhe, wenn sie schon genau diese Pakete ausliefert
   (`unchanged`), nachdem er geprüft hat, dass jedes Paket da ist;
7. nimmt er sonst die Paketdateien des freigegebenen Stands dazu, die der
   neue Index nicht mehr nennt, für `TUXBOX_FEED_KEEP_DAYS` Tage, nachdem ein
   Index sie zuletzt nannte (eine Datei darunter, die an den Prüfungen aus
   Schritt 3 scheitern würde, bleibt draußen), und lädt den Baum nach
   `<linie>/.gen/<machine>/<build id>/` hoch, neben die Generation, die die
   Boxen lesen; unveränderte Dateien werden Hardlinks auf die vorige
   Generation, und was ein abgebrochener Upload derselben Kennung dort
   hinterließ, verschwindet;
8. prüft er die neue Generation per HTTPS: jedes `Packages.gz` Byte für Byte,
   jedes Paket über seine Größe, `highwater.json` und `line.json`;
9. vermerkt er die Generation im Feed-Zustand auf dem Build-Host
   (`<work_root>/state/feed/<linie>/<machine>/`);
10. stellt er den *Zeiger* `<linie>/<machine>`, einen symbolischen Link auf
    dem Server, auf die neue Generation um und prüft, dass die Linie sie nun
    ausliefert (`released`).

Ein Fehler beim Freigeben eines Feeds lässt nur den Feed dieser Maschine
scheitern (`failed`), mit einem Issue; die Boxen lesen die vorige Generation,
bis der Zeiger umgestellt ist. In einem Image-Lauf kommen nur die Images
einer Maschine ins Release, deren Feed freigegeben oder unverändert ist; die
Release-Seite nennt die anderen als ohne Image. Der angehaltene Feed eines
Image-Laufs bleibt, bis er freigegeben oder von Hand gelöscht wird. Ein
Paketlauf behält die angehaltenen Feeds der neuesten drei Paketläufe und
entfernt ältere, wenn er beginnt.

## Berichte und `status`

Die Lauf-Mail an `TUXBOX_MAIL_TO` nennt den Feed-Status jeder Maschine. Für
eine angehaltene oder gescheiterte Maschine eröffnet der Lauf ein Issue in
`TUXBOX_REPO`: `[feed] <machine> angehalten` nennt die Befunde, ihren
Fingerabdruck und den Befehl, mit dem es weitergeht;
`[feed] <machine> fehlgeschlagen` enthält den Fehler. Ein späteres Anhalten
mit demselben Fingerabdruck kommt als Kommentar ins offene Issue. Das Werkzeug
schließt keine Issues; schließe sie, sobald der Feed wieder online ist.

Die Mail sagt auch, wenn das Release nicht herauskam oder seine Kopie unter
`TUXBOX_ARCHIVE_ROOT` scheiterte, und nennt den Befehl, der den Rest erledigt.
Eine gescheiterte Kopie macht kein Release rückgängig.

`tuxbox-release status` zeigt den neuesten Lauf, dann, was der Feed-Zustand
jeder Maschine enthält:

```console
$ tuxbox-release status
Lauf 20261202T030000Z
  preflight  ok
  update     ok
  build      ok
  collect    ok
  publish    ok
  finish     ok
  h7         ok, Feed released, Generation 20261202T030000Z
  hd51       ok, Feed held, Generation 20261101T030000Z, Fingerabdruck 3f2a9c0d1b7e
             freigeben: tuxbox-release approve --machine hd51 --run 20261202T030000Z --fingerprint 3f2a9c0d1b7e
Feed-Linie 4.0
  h7         Generation 20261202T030000Z
  hd51       Generation 20261101T030000Z
```

Je Maschine siehst du den Build-Status, den Feed-Status (`released`,
`unchanged`, `held` oder `failed`), die Generation, die der Build-Host für sie
vermerkt hat (bei einem gescheiterten Feed `aufgezeichnete Generation`, die
nicht online sein muss) und bei einem angehaltenen Feed den Fingerabdruck.
Unter einem angehaltenen Feed sagt eine zweite Zeile, wie es weitergeht:

- `freigeben: tuxbox-release approve ...`, wenn jeder Befund freigebbar ist;
- `neu nummerieren: tuxbox-release renumber ...`, wenn `backwards` der einzige
  Befund ist, der sich nicht freigeben lässt;
- `neu nummeriert (Rezepte: <n>), naechsten Lauf abwarten`, sobald das
  geschehen ist;
- `Lauf verbraucht, naechsten Lauf abwarten`, wenn sich der Lauf nicht mehr
  freigeben lässt;
- sonst `nicht freigebbar`.

Unter `Feed-Linie` zeigt jede Maschine die Generation, die ihr Feed-Zustand
vermerkt hat, und nach einem Zurückdrehen `zurueckgedreht auf <generation>`.

Zwei weitere Zeilen folgen auf die Maschinen, solange das Release des neuesten
Image-Laufs nicht fertig (`nicht fertig`) oder nicht archiviert
(`nicht archiviert`) ist:

```text
Release v4.0.35.501-2026.12 des Laufs 20261202T030000Z ist nicht fertig, nachholen ohne neuen Bau:
  tuxbox-release publish --run 20261202T030000Z
```

Hat ein Zurückdrehen Pakete seiner Images zurückgenommen, sagt stattdessen
eine Zeile, dass das Release nicht mehr hinausgeht (`geht nicht mehr hinaus`)
und der Monat einen neuen Image-Lauf braucht.

## Der Wächter

`opkg` installiert ein Paket nur, wenn seine Version höher ist als die
installierte, und es vertraut darauf, dass ein Dateiname für einen Inhalt
steht. Ein Feed, der eine der beiden Regeln bricht, lässt Boxen zurück. Bevor
ein neuer Feed den veröffentlichten ersetzt, vergleicht der Wächter deshalb
jedes Paket mit der *Hochwassertabelle*, der höchsten je veröffentlichten
Version jedes Pakets der Maschine, und mit den Dateien des zuletzt
freigegebenen Stands. Jedes Problem ist ein *Befund*, und schon ein Befund
hält den Feed an. Manche Arten lassen sich für einen Lauf freigeben; die
anderen brauchen eine Änderung in den Layern und einen neuen Lauf. Eine
Freigabe gilt nicht weiter: Jeder Lauf mit Befunden wird angehalten.

| Befund | Was er bedeutet | Freigebbar? | Was zu tun ist |
|---|---|---|---|
| `backwards` | Ein Paket hat eine niedrigere Version als die höchste veröffentlichte. | nein | Wurde ein Layer-Stand zurückgenommen (ein Pin zurückgesetzt, ein Revert) und gibt der Shared-State-Cache den früheren Bau mit seiner niedrigeren Revision heraus: `renumber`. Wurde die Version selbst gesenkt: im Rezept die Epoche `PE` anheben. Kam ein neuer Teil in `PR` hinzu (aus `r1.3.12` wurde `r1.3.1.0`): ihn wieder herausnehmen oder ihm eine Zahl über dem veröffentlichten Zähler geben, siehe `same-version-changed`. Ohne den Teil zählt der nächste Bau die alten Nummern weiter, außer er gibt einen früheren Stand aus dem Shared-State-Cache heraus: dann `renumber` wie oben. |
| `same-version-changed` | Ein Paket kommt mit der höchsten veröffentlichten Version, aber anderem Inhalt. | nein | Im Rezept `PR` anheben, damit das Paket eine höhere Version bekommt, und zwar einen Teil, den `PR` schon hat: `r3` auf `r4` in einem `.bb`, `PR:append = ".1"` auf `".2"` in einem `.bbappend`. Gibt es keinen, bekommt ein neuer Teil eine Zahl über dem veröffentlichten Zähler, der letzten Zahl der Version: Bei `r1.3.12` ergibt `PR:append = ".13"` die Version `r1.3.13.0` und höher; `".1"` ergäbe `r1.3.1.0` und höher, das der Wächter als `backwards` anhält. |
| `same-file-changed` | Eine Datei gleichen Namens ist mit anderem Inhalt veröffentlicht. | nein | Wie bei `same-version-changed`. |
| `vanished` | Ein veröffentlichtes Paket ist nicht mehr im Feed und steht nicht auf der Entfernungsliste. | ja | Ging es absichtlich ohne Nachfolger: auf die Entfernungsliste setzen. Ersetzt es ein Nachfolger oder sollen Boxen es behalten: freigeben. Ging es versehentlich: den Layer korrigieren. |
| `kernel-bound-changed` | Ein Paket, das an den laufenden Kernel gebunden ist, hat sich geändert: Es heißt `kernel` oder `kernel-*`, hängt von `kernel-<version>` ab oder hat Dateien unter `/lib/modules`. | ja | Freigeben, wenn das Paket weiter zum Kernel der Linie passt; sonst korrigieren. |
| `kernel-image-changed` | Das Kernel-Abbild weicht von dem ab, mit dem die Linie begann. | nein | In dieser Linie nicht veröffentlichbar. Herausfinden, warum der Kernel anders herauskam, und das zurücknehmen; ein gewollter Kernel-Wechsel beginnt eine neue Linie. |
| `too-many-changes` | Mehr Pakete haben sich geändert, als `TUXBOX_FEED_CHANGE_LIMIT` erlaubt. | ja | Freigeben, wenn so viele Änderungen erwartet sind, etwa nach einem Toolchain-Update oder einer neuen `TUXBOX_PR_AUTHORITY`. |
| `rolled-back` | Ein `feed-rollback` hält die Linie an. | ja | Den Lauf freigeben, dessen Stand als Nächstes hinausgehen soll. |

Die erste Freigabe des Feeds einer Maschine in einer Linie hat nichts zum
Vergleichen und geht ohne Befunde online.

## Die vier Befehle

Alle vier nehmen die Laufsperre und starten nicht, solange ein Lauf sie hält.
Nur `publish` braucht das GitHub-Token. Jeder sagt bei Erfolg, was er getan
hat; lehnt er ab, nennt er den Grund und endet mit `1` (mit `2` bei einer
unbekannten Maschine oder einer fehlerhaften Lauf-Kennung oder einem
fehlerhaften Fingerabdruck).

### `approve`: einen angehaltenen Feed veröffentlichen

```console
$ tuxbox-release approve --machine hd51 --run 20261202T030000Z --fingerprint 3f2a9c0d1b7e
Feed von hd51 freigegeben: der Stand des Laufs 20261202T030000Z ist online.
```

Lauf-Kennung und Fingerabdruck nimmst du aus dem Issue oder aus `status`.
`approve` lässt den Wächter den Feed, den der Lauf behalten hat, noch einmal
prüfen, gegen die Linie, wie sie jetzt ist. Nur wenn er denselben
Fingerabdruck findet und jeder Befund freigebbar ist, veröffentlicht er genau
diesen Feed als Generation `<run>` und entfernt die behaltene Kopie.
Freigegebene `vanished`-Pakete werden als weg vermerkt. `approve`
veröffentlicht nur den Feed: Ein Monats-Release, das die Box ausließ, bleibt
so bis zum nächsten Image-Lauf.

### `renumber`: Pakete neu nummerieren, die niedriger zurückkamen

```console
$ tuxbox-release renumber --machine hd51 --run 20261202T030000Z
Fuer hd51 werden beim naechsten Lauf neu gebaut und neu nummeriert: neutrino
```

Nimm ihn, wenn der Lauf wegen `backwards` angehalten ist, weil ein
Layer-Stand zurückgenommen wurde. Er liest das Rezept jedes
`backwards`-Pakets aus dem Feed, den der Lauf behalten hat, und verwirft die
Objekte dieses Rezepts im Shared-State-Cache, mit `bitbake -c cleansstate` im
Build-Container der Maschine und mit deren vorhandener Baukonfiguration. Der
nächste Lauf baut diese Rezepte neu, und der PR-Dienst nummeriert sie höher
als zuvor. Hochgeladen wird nichts. Starte den nächsten Lauf mit
`tuxbox-release run --packages-only` von Hand, wenn du nicht warten willst.
Das Log geht nach `<work_root>/runs/<build id>/renumber-<m>.log`.

`renumber` wirkt nur auf den neuesten Lauf, der einen Feed für die Maschine
vermerkt hat, und nur einmal je Lauf; ein zweiter Aufruf gibt
`Fuer hd51 ist der Lauf 20261202T030000Z schon neu nummeriert (neutrino); naechsten Lauf abwarten`
aus. Das Rezept, das das Kernel-Abbild liefert, lehnt er ab, außer du gibst
`--allow-kernel` dazu: Ein neuer Bau des Kernels kann von dem Image abweichen,
mit dem die Linie begann, und der Wächter hielte dann jeden späteren Lauf
wegen `kernel-image-changed` an, was sich in dieser Linie nicht freigeben
lässt. Er hilft nicht, wenn die Version selbst gesenkt wurde; das braucht ein
höheres `PE`.

### `feed-rollback`: eine frühere Generation wieder ausliefern

```console
$ tuxbox-release feed-rollback --machine hd51 --generation 20261101T030000Z
Feed von hd51 zurueckgedreht auf 20261101T030000Z (neue Generation 20261202T101500Z). Die naechste Freigabe fuer hd51 braucht "tuxbox-release approve".
```

`feed-rollback` veröffentlicht eine frühere Generation noch einmal, als neue
Generation und ohne den Wächter. Der Feed-Zustand behält die Indizes der
neuesten 30 Generationen
(`<work_root>/state/feed/<linie>/<machine>/generations/`); die Paketdateien
des Ziels müssen noch im Feed-Zustand liegen, der eine abgelöste Datei
`TUXBOX_FEED_KEEP_DAYS` Tage behält. Die Hochwassertabelle
bleibt, wie sie war. Eine Generation, deren Pakete die Prüfungen aus Schritt 3
auf Update-Adresse und Schlüssel nicht bestehen, wird abgelehnt, bevor etwas
veröffentlicht ist.

Ein Zurückdrehen bewahrt Boxen, die noch nicht aktualisiert haben, vor dem
schlechten Stand. Boxen, die es schon getan haben, behalten ihre neueren
Pakete, denn das Update installiert keine niedrigeren Versionen. Spätere
Feeds werden weiter gegen diese Versionen geprüft, also muss die Korrektur
mit höheren Versionen kommen.

Ein Image, das mit den zurückgenommenen Paketen gebaut wurde, darf nicht mehr
hinaus. Hat ein Image-Lauf sein Release offen gelassen, lehnt
[`publish`](#publish-ein-release-fertigstellen-das-ein-lauf-offen-ließ) es von
da an ab, auch wenn schon ein späterer Feed online ist. `feed-rollback` nennt
jedes solche Release (`Warnung: das offene Release`); starte dann für den Monat
einen neuen Image-Lauf.

Es ist auch die Reparatur einer kaputten Linie. Meldet ein Lauf
`Reparatur: tuxbox-release feed-rollback --machine hd51 --generation <Generation>`
oder dass die Linie unvollständig ist (`die Linie ist unvollstaendig`), drehst
du auf die letzte gute Generation zurück.

### `publish`: ein Release fertigstellen, das ein Lauf offen ließ

```console
$ tuxbox-release publish --run 20261202T030000Z
Release v4.0.35.501-2026.12 des Laufs 20261202T030000Z wird fertiggestellt (7 Dateien, das kann dauern)
Release des Laufs 20261202T030000Z fertig: https://github.com/tuxbox-neutrino/images/releases/tag/v4.0.35.501-2026.12
```

Nimm ihn, wenn ein Image-Lauf alles gebaut hat, sein Release aber nicht
herauskam, weil GitHub zu lange Fehler meldete oder der Lauf abgebrochen
wurde. Die Mail des Laufs, `status` und die Mail von `tuxbox-release deadman`,
dem Alarm für einen Monat ohne fertigen Image-Lauf, nennen den vollständigen
Befehl.

Er nimmt die Dateien, die der Lauf in
`<work_root>/artifacts/<build id>/images/` behalten hat, prüft sie gegen ihre
`SHA256SUMS` und erledigt den Rest so, wie der Lauf es getan hätte:
Release-Notes, Uploads, Veröffentlichen und die Kopie unter
`TUXBOX_ARCHIVE_ROOT`. Einen Entwurf, den der Lauf begonnen hat, setzt er
fort; das Release eines Laufs mit `--keep-draft` bleibt ein Entwurf, außer
jemand hat es inzwischen von Hand veröffentlicht. Gebaut wird nichts, und die
Feeds bleiben, wie sie sind. Danach gilt der Monat als fertig. Scheitert der
Befehl, gib ihn noch einmal. Fehlt nur die Kopie unter `TUXBOX_ARCHIVE_ROOT`,
holt er genau die nach.

Er lehnt den Lauf ab,

- wenn der Lauf endete, bevor es etwas zu veröffentlichen gab; starte dann
  einen neuen Image-Lauf;
- wenn ein späterer Lauf ein Release vorbereitet hat: Dessen Images sind
  neuer. Stelle dann jenes fertig. Ein späterer Lauf, der das veröffentlichte
  Release nur gelassen hat, wie es ist, zählt nicht;
- wenn der Feed einer Maschine des Releases auf eine Generation vor der des
  Images zurückgedreht wurde: Das Image hat die zurückgenommenen Pakete. Starte
  dann einen neuen Image-Lauf;
- wenn eine der Dateien fehlt oder verändert wurde.

Er endet mit `Nichts geaendert:` und dem Grund,

- wenn GitHub nicht sagt, was das Release enthält. Gib den Befehl später noch
  einmal;
- wenn das Release schon veröffentlicht ist und so bleiben muss: Es enthält
  Images einer Maschine, die dieser Lauf nicht veröffentlicht, etwa nach einem
  zweiten Lauf im Monat, oder der Lauf hatte `--keep-draft` und das Release
  enthält Dateien eines anderen Laufs. Der Monat hat dann sein Release, und
  offen ist nichts mehr.

## Fälle, die dir begegnen

**Ein verbrauchter Lauf.** `status` zeigt
`Lauf verbraucht, naechsten Lauf abwarten`, und `approve` lehnt ab mit
`Feed hd51: der Lauf 20261202T030000Z ist verbraucht; den naechsten Lauf abwarten`.
Eine Freigabe gilt nur für den Stand, gegen den die Befunde geprüft wurden.
Haben sich die Befunde seit dem Lauf geändert, etwa weil zwischendurch eine
andere Generation online ging, oder wurde ein `approve` mitten im Hochladen
abgebrochen, lässt sich der Lauf nicht mehr freigeben. Warte
den nächsten Lauf ab, oder starte einen mit
`tuxbox-release run --packages-only`; er wird neu beurteilt.

**Ein abgebrochenes `approve`.** Gib denselben Befehl noch einmal. Der
Feed-Zustand merkt sich eine Freigabe von ihrem Beginn bis zum Abschluss;
solange eine offen ist, ergänzt `status` die Zeile der Maschine um
`Freigabe des Laufs 20261202T030000Z nicht abgeschlossen`. War der Zeiger
schon umgestellt, prüft der Befehl, was die Linie ausliefert, vermerkt die
Freigabe und entfernt die behaltene Kopie. Wurde die Generation vollständig
hochgeladen, der Zeiger aber nicht umgestellt, prüft der Befehl die Generation
auf dem Server noch einmal, stellt den Zeiger um und schließt ab. Nur ein
abgeschnittenes Hochladen verbraucht den Lauf:
`Feed hd51: die Generation 20261202T030000Z liegt nach einem abgebrochenen Versuch schon auf dem Server; den naechsten Lauf abwarten`.
Ein Fehler vor dem Upload hinterlässt nichts: Der behaltene Feed bleibt wie
gebaut, der nächste Lauf wird beurteilt, als hätte es keine Freigabe gegeben,
und du kannst denselben Befehl noch einmal geben.

**Eine Freigabe, die noch offen ist.** Ein Lauf, ein `approve` oder ein
`feed-rollback`, der beginnt, während eine Freigabe offen ist, erledigt sie
zuerst. Eine Freigabe, die schon online ist, wird abgeschlossen, bevor etwas
anderes beurteilt wird. Solange sich die Linie nicht lesen lässt, halten ein
Lauf und ein `approve` an mit
`Feed hd51: die Freigabe des Laufs 20261202T030000Z ist nicht abgeschlossen und die Linie laesst sich nicht lesen`;
ein Zurückdrehen geht weiter.

**Ein angehaltener Feed, der weg ist.** Die Meldung
`Feed hd51: der angehaltene Stand des Laufs 20261202T030000Z liegt nicht mehr vor; den naechsten Lauf abwarten`
heißt, dass ein späterer Paketlauf ihn entfernt hat oder dass er von Hand
gelöscht wurde. Gib stattdessen einen späteren Lauf frei.

**Das Anhalten nach einem Zurückdrehen.** Nach `feed-rollback` wird jeder
spätere Lauf der Maschine mit dem Befund `rolled-back` angehalten, was er
sonst auch findet. Das Anhalten wird gesetzt, bevor etwas veröffentlicht
wird, also bleibt es, wenn das Zurückdrehen scheitert. Gib den Lauf frei,
dessen Stand als Nächstes hinausgehen soll; das beendet das Anhalten.

**Ein Zurückdrehen, das an der ausgelieferten Tabelle hängt.** `feed-rollback`
vergleicht die Tabelle der veröffentlichten Versionen, die die Linie
ausliefert, mit der eigenen. Ist die Datei auf dem Server so beschädigt, dass
sie sich noch als Tabelle lesen lässt, hält es an, zum Beispiel mit
`Feed hd51: a 1.1-r0 hat lokal und auf dem Server verschiedene Pruefsummen`.
Entferne `highwater.json` aus der Generation, die die Linie ausliefert, auf
dem Feed-Server und gib den Befehl noch einmal: Er warnt dann
`Warnung: der Linie von hd51 fehlen Angaben (highwater.json fehlt); die Rueckdrehung nimmt, was der Feed-Zustand hat`
und arbeitet mit der Tabelle des Build-Hosts.

## Die PR-Datenbank

`opkg` installiert nur höhere Versionen, also muss jeder neue Bau eines
Pakets eine höhere Revision bekommen als jede veröffentlichte. Das erledigt
der *PR-Dienst* von BitBake: Er gibt jedem neuen Bau eines Rezepts die
nächste Nummer in seiner Revision (das `N` in `r0.N`). Eine Datenbank
nummeriert alle Maschinen der Installation, und jeder Bau der Linie muss
dieselbe Datenbank fragen. Das Werkzeug reicht sie in jeden Build-Container,
wenn `TUXBOX_PR_AUTHORITY` gesetzt ist.

Der Dienst zählt je Rezept, Version, `PR` und Paketarchitektur. Eine
Änderung am Rezept braucht deshalb keine Änderung an `PR`: Ändert sie die
Signatur des Paketierschritts, bekommt der Bau von selbst die nächste Nummer
seiner Zählung; sonst behält das Paket seine Nummer. Niedriger als eine
veröffentlichte kann eine Version trotzdem ausfallen: Ein früherer
Rezeptstand, dessen Bau aus dem Shared-State-Cache zurückkommt, behält seine
alte Nummer (der `backwards`-Fall, den `renumber` behandelt); ein Rezept,
das in eine andere Paketarchitektur wechselt, beginnt eine neue Zählung bei
0, und ebenso ein neuer Teil in `PR`. Änderst du `PR` eines Rezepts, das der
Feed schon führt, dann heb einen Teil an, den `PR` schon hat. Ein neuer
Teil, etwa ein erstes `PR:append` in einem `.bbappend`, tritt an die Stelle
des Zählers, und der Dienst beginnt dahinter eine neue Zählung: Aus
`r1.3.12` wird `r1.3.1.0` und höher, eine niedrigere Version, die der
Wächter als `backwards` anhält. Siehe `same-version-changed` unter
[Der Wächter](#der-wächter).

Die Datenbank liegt in `<work_root>/state/persist/prserv.sqlite3`. Nach den
Bauten jedes Laufs kopiert der Lauf sie nach
`<archive_root>/prserv/<build id>/prserv.sqlite3`; die neuesten 30 Kopien
bleiben.

Datenbank und veröffentlichter Feed gehören zusammen. Ohne die Datenbank
wiederholen sich Revisionsnummern. Die Regel: **Eine Datenbank, die ersetzt
oder zurückgespielt wird, bekommt eine neue `TUXBOX_PR_AUTHORITY`.** Ist die
Datenbank verloren oder beschädigt, spiel die neueste Sicherung zurück und
gib der Einstellung einen neuen Wert. Dann:

- Der Name der Datenbank ist Teil der Signatur des Schritts, der die Nummern
  erfragt, also fragt beim nächsten Lauf jedes Rezept neu. Ein Rezept, das
  gegen andere Rezepte baut, wird neu gebaut und paketiert, was viel länger
  dauert als sonst, und bekommt eine neue Nummer über allen, die zuvor
  vergeben wurden. Aus der neuesten Sicherung zurückgespielt, liegt das über
  jeder veröffentlichten Version. Ein Rezept, das gegen nichts anderes baut
  (Datenpakete, Paketgruppen, der Kernel), behält seine Version; seine Pakete
  werden mit demselben Inhalt neu geschrieben.
- Die meisten Pakete der Linie ändern ihre Version. Der Wächter hält den Lauf
  wegen `too-many-changes` an (und wegen `kernel-bound-changed` für geänderte
  Pakete, die zum Kernel gehören); prüfe ihn und gib ihn frei. Die Boxen laden
  danach die geänderten Pakete neu.
- Die Linie kann nur weitergehen, wenn das neu gebaute Kernel-Abbild genau so
  herauskommt wie das, mit dem die Linie begann. Tut es das nicht, meldet der
  Wächter `kernel-image-changed`, was sich nicht freigeben lässt, und die
  Linie endet dort.
- Mach nie mit einer leeren Datenbank weiter: Sie zählt wieder von unten,
  und der Wächter hält die Pakete als `backwards` oder
  `same-version-changed` an.

## Der Feed-Server

**Upload-Konto.** Das Werkzeug lädt per rsync über ssh hoch und braucht keine
Shell auf dem Server: Jede Änderung dort ist eine rsync-Übertragung.
Beschränke den Schlüssel des Kontos mit rrsync auf die Feed-Wurzel und lass
`TUXBOX_FEED_DEST` auf einen ssh-Host-Alias zeigen (`feed-host:`). rsync auf
dem Build-Host und auf dem Server muss `--mkpath` und `--fsync` kennen, die
der Upload nutzt.

**Aufbau.** Unter der Feed-Wurzel hat jede Linie ein Verzeichnis:

```text
<linie>/.gen/<machine>/<generation>/   ein vollständiger Feed je Generation
<linie>/<machine>                      Zeiger: symbolischer Link auf .gen/<machine>/<generation>
```

Jede Generation trägt außerdem `highwater.json` und `line.json`; `line.json`
nennt die Generation, die Prüfsumme des Kernel-Abbilds der Linie und ein
Zurückdrehen.

**Webserver.** Ein statischer Webserver liefert die Feed-Wurzel unter
`TUXBOX_FEED_BASE_URL` aus, für die Linie per HTTPS. Er muss dem Zeiger-Link
folgen, `HEAD`-Anfragen mit der Dateigröße in `Content-Length` beantworten
und darf nicht umleiten: Der Lauf lehnt eine Weiterleitung ab, wenn er den
Feed prüft. Das Werkzeug prüft das Zertifikat gegen den Zertifikatsspeicher
des Build-Hosts; die Boxen prüfen es ebenfalls.

**Alte Generationen.** Das Werkzeug löscht nie ein Generationsverzeichnis auf
dem Server. Unveränderte Dateien sind Hardlinks auf die vorige Generation,
also kostet eine neue Generation nur ihre neuen Dateien.
`TUXBOX_FEED_KEEP_DAYS` (Standard `60`) legt fest, wie lange eine Paketdatei,
die der Index nicht mehr nennt, in den folgenden Generationen bleibt, damit
eine Box, die einen älteren Index gelesen hat, ihre Dateien noch findet.
Entfernst du alte Generationen von Hand, behalte die, die der Zeiger nennt.

**Alte Monatsfeeds.** Das Werkzeug schreibt nur unter `<linie>/`. Die Feeds
der Monatsimages von vor der Linie (`<YYYY.MM>/<machine>/`) bleiben, wo sie
sind. Liefere sie weiter per einfachem HTTP aus: Die Boxen mit diesen Images
lesen sie so.

## Eine Linie beginnen

1. **Zuerst den Updater veröffentlichen.** Das Image nimmt `opkg-upgrade.sh`
   und `system-update` beim Bau aus dem Repository des Updaters, mit dem
   neuesten Commit seines Zweigs `master`
   (`meta-tuxbox/recipes-devtools/opkg/opkg_%.bbappend`). Ein Image, das vor
   der Veröffentlichung des Updaters gebaut wird, trägt den alten.
2. **Die Linie einstellen:** `TUXBOX_FEED_LINE`, `TUXBOX_PR_AUTHORITY`,
   `TUXBOX_FEED_BASE_URL` und `TUXBOX_FEED_DEST`.
3. **Einen Kandidatenlauf machen:** `tuxbox-release run --keep-draft`. Er baut
   jede Maschine und bringt die Feeds der Linie online, lässt das
   GitHub-Release aber als Entwurf stehen. Ist das Release des Monats unter
   demselben Tag schon veröffentlicht, bleibt es, wie es ist, und es gibt
   keinen Entwurf; die Mail des Laufs sagt das.
4. **Auf einer Box prüfen.** Flashe das Entwurfs-Image auf eine Testbox; ohne
   Entwurf nimmst du es aus `<work_root>/artifacts/<build id>/images/`.
   Prüfe, dass `/etc/opkg/base-feeds.conf` die Linie nennt und dass
   *System aktualisieren* mit `[OK]` endet.
5. **Veröffentlichen:** den Release-Entwurf auf GitHub veröffentlichen. Ohne
   Entwurf startest du `tuxbox-release run`: Er baut neu und stellt seine
   Images in das veröffentlichte Release.

Boxen mit einem älteren Monatsimage müssen einmal mit einem Image der Linie
geflasht werden; sag das ihren Besitzern.

## Gut zu wissen

- Pakete der gemeinsamen CPU-Architektur werden für jede Maschine eigens
  gebaut. Dasselbe Paket kann deshalb auf zwei Maschinen eine andere Revision
  tragen. Jede Maschine hat ihren eigenen Feed, das schadet also nicht;
  kopiere aber nie Pakete aus dem Feed einer Maschine in den einer anderen.
- Ein Spiegel in `TUXBOX_MIRRORS` muss der Shared-State-Cache eines anderen
  Hosts sein, nie eine Kopie des eigenen: Er gäbe die Pakete zurück, die
  `renumber` entfernt hat.
