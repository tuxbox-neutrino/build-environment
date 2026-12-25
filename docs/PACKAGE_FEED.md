# Package Feed of a Version Line

Deutsch: [de/PACKAGE_FEED.md](de/PACKAGE_FEED.md)

Released Tuxbox-OS images get new software from a package feed. The first
part of this page is for everyone who runs a box: how updates reach it. The
second part is for the person who operates the release build host and the
feed server.

For people with a box:

- [The version line](#the-version-line)
- [Updating a box](#updating-a-box)
- [How the image content follows the feed](#how-the-image-content-follows-the-feed)

For the operator:

- [Settings](#settings)
- [Two kinds of runs](#two-kinds-of-runs)
- [What a run does with a machine's feed](#what-a-run-does-with-a-machines-feed)
- [Reports and `status`](#reports-and-status)
- [The guard](#the-guard)
- [The four commands](#the-four-commands)
- [Cases you will meet](#cases-you-will-meet)
- [The PR database](#the-pr-database)
- [The feed server](#the-feed-server)
- [Starting a line](#starting-a-line)
- [Good to know](#good-to-know)

## The version line

A *version line* is a series of images and packages that share one kernel and
one package feed. It has a short name such as `4.0`. Every machine has a feed
of its own in the line, for example:

```text
https://feed.example.org/ipk/4.0/hd51/
```

Below it are three directories: `all` for packages that run on every box, one
for the CPU type of the box, and one named after the machine (`hd51`).

What this means for your box:

- You flash once with an image of the line. From then on the box keeps itself
  current with packages from the feed. You flash again only to move to a new
  line, or because you want to.
- The monthly image is a snapshot of the feed. A box that is kept up to date
  has the same packages as the newest image of its line.
- The kernel is the exception: it reaches a box only with a flashed image.
  Installing the kernel package does not write the kernel partition (on
  hd51, hd60 and h7), and the update skips kernel packages. A real kernel
  change therefore starts a new line.
- A box flashed with a monthly image from before the line looks at the feed
  of its month and gets nothing from the line. Flash it once with an image of
  the line.

To see which feed your box uses, look at `/etc/opkg/base-feeds.conf`. A box of
the line `4.0` has lines like these:

```text
src/gz	all	https://feed.example.org/ipk/4.0/hd51/all
src/gz	hd51	https://feed.example.org/ipk/4.0/hd51/hd51
```

If the URLs start with `http://` and name a month such as `2026.11` where the
line would be, the box was flashed with a monthly image from before the line.

## Updating a box

In Neutrino's *Package Management* (in the software update menu), press the
red button *System update*. From a shell on the box, the same is
`system-update`. It:

1. refreshes the package lists from the feed;
2. upgrades `systemd`, `busybox` and `coreutils` first, then every other
   package the feed has in a newer version;
3. skips kernel and kernel module packages (`kernel`, `kernel-*`, `kmod-*`)
   and every package whose version in the feed is lower than the installed
   one;
4. removes the packages the image dropped (see the removal list below);
5. ends with one status line: `[OK]`, `[Warn]` when some packages failed, or
   `[Error]` when the update was aborted. The log is `/tmp/opkg-upgrade.log`.

Two things the box needs:

- **HTTPS and the right time.** `opkg` fetches the feed over HTTPS and checks
  the server's certificate. A certificate is valid only between two dates, so
  with a clock that is far off the update fails. The image includes `chrony`
  to set the clock from the network.
- **No recommended packages.** The images are built without packages that
  other packages merely recommend, and the update does not add them either.
  `/etc/opkg/opkg.conf` carries `option no_install_recommends 1`, so a package
  you install by hand with `opkg install` does not bring them in. If you want
  a recommended package, install it by its name.

## How the image content follows the feed

The image installs its content through one package, the *meta package*
`tuxbox-image-content`. It depends on every package the image lists
(`TUXBOX_IMAGE_CONTENT` in
`meta-tuxbox/recipes-distros/tuxbox/image/tuxbox-image-content.inc`). When a
newer state adds a package to that list, the meta package arrives in a higher
version with the new dependency, and the update installs the new package. A
release build raises the version of the meta package by itself (see
[the PR database](#the-pr-database)).

Packages that leave the image without a successor go on the *removal list*:
`TUXBOX_REMOVED_PACKAGES` in
`meta-tuxbox/recipes-distros/tuxbox/image/tuxbox-image-content.bb`. The meta
package carries the list as `/usr/share/tuxbox/removed-packages`, and the
update removes every listed package that a box still has.

- Keep a name on the list for the whole line. A box may skip any number of
  feed states and must still learn that the package is gone.
- A package that another one replaces needs no entry: its successor names it
  in `RREPLACES` and `RCONFLICTS`.
- The companions of a listed package from the same recipe need no entry
  either: names that add `-dbg`, `-dev`, `-doc`, `-staticdev`, `-src`,
  `-ptest`, `-lic` or `-locale-...` to the listed name. The guard lets them
  leave with the listed package when the last released index names the same
  recipe for both.
- The build stops when the list names a package that `tuxbox-image-content`
  itself depends on.
- A published package that leaves the feed without being listed is held by
  the guard as `vanished` (see [the guard](#the-guard)).

## Settings

This part is for the operator. The release tool `automation/tuxbox-release`
builds every machine in a container and releases its feed. Its messages,
mails and issues are in German, most of them written without umlauts; this
page quotes them as the tool prints them. The examples call it
`tuxbox-release`, as its issues do.

Every command reads its settings from `/etc/tuxbox-release.env`; `--env <file>`
names another file. Start from
[`automation/tuxbox-release.env.example`](../automation/tuxbox-release.env.example):
its header describes every command. The file holds the GitHub token, so the
tool refuses it when others can read it (`chmod 0640`).

| Setting | Meaning |
|---|---|
| `TUXBOX_FEED_BASE_URL` | Public HTTPS base of the feed as the boxes reach it, such as `https://feed.example.org/ipk`. It goes into every image; the line and the machine are appended. A local host name or a private address is refused. |
| `TUXBOX_FEED_DEST` | rsync destination of the upload, ending in `:` or `/`: `feed-host:` for an account that rrsync restricts to the feed root, `feed-host:/srv/feed/` for a plain login, `/srv/feed/` for a local path. |
| `TUXBOX_FEED_LINE` | Name of the line, such as `4.0`: letters, digits, `.`, `_` and `-`, starting with a letter or digit. A month such as `2026.12` is refused. |
| `TUXBOX_PR_AUTHORITY` | Short name of the PR database that numbers the line's packages, such as `a1`. Give it a new value whenever the database is replaced, reset or restored. |
| `TUXBOX_FEED_KEEP_DAYS` | Days a package file stays in the feed after no index names it any more (default `60`). |
| `TUXBOX_FEED_CHANGE_LIMIT` | Package changes one publication may carry before the guard holds it (default `300`; `0` turns the check off). |
| `TUXBOX_MIRRORS` | Shared-state caches of other hosts, as absolute paths. Never a copy of this host's own cache. |
| `TUXBOX_WORK_ROOT` | Holds the run states, the build host's record of each feed (the *feed store*), the PR database and held feeds. |
| `TUXBOX_ARCHIVE_ROOT` | Receives the backups of the PR database and a copy of every image run that reached its release, a draft too: images, package lists and build-log scans. |
| `TUXBOX_REPO`, `GH_TOKEN` | Repository that receives the issues, and the token for it. |
| `TUXBOX_MAIL_TO` | Address of the run mails, sent with `msmtp`. |

The first four are required for a real run; without them a run stops before
it builds. `approve`, `renumber`, `feed-rollback` and `publish` need them as
well.

## Two kinds of runs

- `tuxbox-release run` is the monthly image run. It builds every machine,
  releases each machine's feed, and then publishes a GitHub release with the
  images of the machines whose feed is online.
- `tuxbox-release run --packages-only` releases the feeds and publishes no
  image. Use it between monthly runs to bring fixes to the boxes. It sends a
  mail only when a feed changed, was held or failed, or something else went
  wrong.

`--dry-run` walks every phase without building or uploading. `--keep-draft`
builds and uploads for real but leaves the GitHub release as a draft; the
feeds go online all the same. A release that is published already under the
same tag stays as it is; the images of the run are then only in
`<work_root>/artifacts/<build id>/images/`.

The repository does not schedule runs: start them from the build host's own
timer or by hand. Runs and the commands that change something take turns: a
run that starts while another one or such a command is at work builds nothing
and sends a mail (`Monatsbuild nicht gestartet`, `Paketlauf nicht gestartet`).
Start it again afterwards.

One failed transfer does not cost a run its result. The `git pull` at the
start, everything the run sends to the feed server or asks it, every step of
the GitHub release and the mail of the run are repeated before they count as
failed. The pauses grow from ten seconds to ten minutes, nearly twenty minutes
in all; the output of the run names them (`neuer Versuch in 10 s`). An upload
that hangs is given up after an hour, so it can take longer. A release that is
still open after that is finished later without another build, see
[`publish`](#publish-finish-a-release-that-a-run-left-open). The mail of
`tuxbox-release deadman` is repeated in the same way.

The release notes count the package changes of each box against the newest
release published on GitHub that carries an image of that box, not against
the last run. Drafts and prereleases do not count, nor does the release the
run itself publishes. A candidate kept as a draft and published by hand later
is therefore what the next run with a new tag compares with. The package lists
of that release are read from the copy below `TUXBOX_ARCHIVE_ROOT` or, when it
is missing there, from `<work_root>/artifacts/<build id>/images/`. No run
removes the images, manifests and package lists of an image run; if you make
room by hand, keep one of the two for the newest release of each box.

A run pulls its checkout before it builds. When the pull brought a new state
of the automation itself (the directory `automation`), the run ends after the
update and starts over once with the code it has just pulled; the first
attempt shows `update: restart` in its state. Start runs with the script of
the checkout under `TUXBOX_WORK_ROOT`
(`<work_root>/build-environment/automation/tuxbox-release`), so that the
restart runs the new code.

## What a run does with a machine's feed

Every run has a build id, a UTC time stamp such as `20261202T030000Z`. A feed
the run publishes becomes the *generation* of that id: one complete copy of
the machine's feed on the server. For each machine the run:

1. builds the machine; the image's package sources point below
   `<TUXBOX_FEED_BASE_URL>/<line>/<machine>`, and the PR service numbers the
   packages;
2. copies the packages and their indexes to
   `<work_root>/artifacts/<build id>/feed/<machine>/`; once every machine is
   built, the run backs up the PR database;
3. reads `/etc/opkg/base-feeds.conf` from the image's flash archive and
   refuses the machine when it does not name exactly the line's feed; it
   refuses it as well when the image's update address
   (`/etc/image-version`, `/etc/tuxbox/image-update.conf`) or that of a
   `tuxbox-feed-config` package in the feed is not the release page with
   `manifest-<machine>.json`, or when the image or a `neutrino` or
   `tuxbox-feed-config` package holds the build host's image server key
   (`image-server/service-key`);
4. reads what the line serves (its indexes, `highwater.json` and `line.json`)
   and merges it with the build host's own record, so a host that lost its
   record or went back to an older copy still compares against what boxes
   may have installed;
5. lets the guard compare the new feed with that; with a finding the feed is
   *held*: it stays where it is, and the run opens an issue;
6. leaves the line alone when it already serves exactly these packages
   (*unchanged*), after checking that every package is there;
7. otherwise adds the package files of the released state that the new index
   no longer names, for `TUXBOX_FEED_KEEP_DAYS` days after an index last
   named them (a file among them that would fail the checks of step 3
   stays out), and uploads the tree to
   `<line>/.gen/<machine>/<build id>/`,
   next to the generation the boxes read; files that did not change become
   hard links to the previous generation, and whatever a stopped upload of
   the same id left there goes;
8. checks the new generation over HTTPS: every `Packages.gz` byte for byte,
   every package by its size, `highwater.json` and `line.json`;
9. records the generation in the feed store on the build host
   (`<work_root>/state/feed/<line>/<machine>/`);
10. switches the *pointer* `<line>/<machine>`, a symbolic link on the server,
    to the new generation, and checks that the line now serves it
    (*released*).

A failure while a feed is released fails only that machine's feed
(*failed*), with an issue; the boxes keep reading the previous generation
until the pointer is switched. In an image run, only a machine whose
feed was released or unchanged gets its images into the release; the release
page names the others as without image. A held feed of an image run stays
until it is approved or deleted by hand. A packages-only run keeps the held
feeds of the newest three packages-only runs and removes older ones when it
starts.

## Reports and `status`

The run mail to `TUXBOX_MAIL_TO` lists the feed status of every machine. For
a held or failed machine the run opens an issue in `TUXBOX_REPO`:
`[feed] <machine> angehalten` lists the findings, their fingerprint and the
command that goes on; `[feed] <machine> fehlgeschlagen` carries the error. A
later hold with the same fingerprint goes into the open issue as a comment.
The tool does not close issues; close them once the feed is online again.

The mail also says when the release did not get out, or when its copy below
`TUXBOX_ARCHIVE_ROOT` failed, and names the command that does the rest. A
failed copy does not undo a release.

`tuxbox-release status` shows the newest run, then what each machine's feed
store holds:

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

Per machine you see the build status, the feed status (`released`,
`unchanged`, `held` or `failed`), the generation the build host recorded for
it (for a failed feed `aufgezeichnete Generation`, which need not be online)
and, for a held feed, the fingerprint. Under a held feed a second line says
how to go on:

- `freigeben: tuxbox-release approve ...` when every finding can be approved;
- `neu nummerieren: tuxbox-release renumber ...` when `backwards` is the only
  finding that cannot be approved;
- `neu nummeriert (Rezepte: <n>), naechsten Lauf abwarten` once that was done;
- `Lauf verbraucht, naechsten Lauf abwarten` when the run can no longer be
  approved;
- `nicht freigebbar` otherwise.

Under `Feed-Linie` each machine shows the generation its store recorded and,
after a rollback, `zurueckgedreht auf <generation>`.

Two more lines follow the machines while the newest image run has a release
that is not finished (`nicht fertig`) or not archived (`nicht archiviert`):

```text
Release v4.0.35.501-2026.12 des Laufs 20261202T030000Z ist nicht fertig, nachholen ohne neuen Bau:
  tuxbox-release publish --run 20261202T030000Z
```

When a rollback took back packages of its images, one line says instead that
the release does not go out any more (`geht nicht mehr hinaus`) and that the
month needs a new image run.

## The guard

`opkg` installs a package only when its version is higher than the installed
one, and it trusts a file name to stand for one content. A feed that breaks
either rule leaves boxes behind. Before a new feed replaces the published one,
the guard therefore compares every package with the *high-water table*, the
highest version ever published for each package of the machine, and with the
files of the last released state. Each problem is a *finding*, and a single
finding holds the feed. Some kinds can be approved for one run; the others
need a change in the layers and a new run. An approval does not carry over:
every run with findings is held.

| Finding | What it means | Approve? | What to do |
|---|---|---|---|
| `backwards` | A package has a lower version than the highest one published. | no | If a layer state was taken back (a pin moved back, a revert) and the shared-state cache hands out the earlier build with its lower revision: `renumber`. If the version itself was lowered: raise the epoch `PE` in the recipe. If a new part was added to `PR` (`r1.3.12` came back as `r1.3.1.0`): take it out again, or give it a number above the published counter, see `same-version-changed`. Without the part the next build continues the old numbers, unless it hands out an earlier state from the shared-state cache: then `renumber` as above. |
| `same-version-changed` | A package comes with the highest published version but other content. | no | Raise `PR` in the recipe so the package gets a higher version, and raise a part `PR` already has: `r3` to `r4` in a `.bb`, `PR:append = ".1"` to `".2"` in a `.bbappend`. Where there is none, give a new part a number above the published counter, the last number of the version: for `r1.3.12`, `PR:append = ".13"` gives `r1.3.13.0` and up; `".1"` would give `r1.3.1.0` and up, which the guard holds as `backwards`. |
| `same-file-changed` | A file of the same name is published with other content. | no | As for `same-version-changed`. |
| `vanished` | A published package is no longer in the feed and not on the removal list. | yes | If it left without a successor on purpose: put it on the removal list. If a successor replaces it, or boxes should keep it: approve. If it left by mistake: fix the layer. |
| `kernel-bound-changed` | A package bound to the running kernel changed: its name is `kernel` or `kernel-*`, it depends on `kernel-<version>`, or it has files below `/lib/modules`. | yes | Approve when the package still fits the kernel of the line; otherwise fix it. |
| `kernel-image-changed` | The kernel image differs from the one the line started with. | no | Not publishable in this line. Find out why the kernel came out different and take that back; a deliberate kernel change starts a new line. |
| `too-many-changes` | More packages changed than `TUXBOX_FEED_CHANGE_LIMIT` allows. | yes | Approve when that many changes are expected, for example after a toolchain update or a new `TUXBOX_PR_AUTHORITY`. |
| `rolled-back` | A `feed-rollback` holds the line. | yes | Approve the run whose state should go out next. |

The first release of a machine's feed in a line has nothing to compare with
and goes online without findings.

## The four commands

All four take the run lock and refuse to start while a run holds it. Only
`publish` needs the GitHub token. Each says what it did when it succeeds; when
it refuses, it prints the reason and exits with `1` (with `2` for an unknown
machine or a malformed run id or fingerprint).

### `approve`: publish a held feed

```console
$ tuxbox-release approve --machine hd51 --run 20261202T030000Z --fingerprint 3f2a9c0d1b7e
Feed von hd51 freigegeben: der Stand des Laufs 20261202T030000Z ist online.
```

Take the run id and the fingerprint from the issue or from `status`.
`approve` runs the guard again on the feed the run kept, against the line as
it is now. Only when it finds the same fingerprint, and every finding can be
approved, it publishes exactly that feed as generation `<run>` and removes the
kept copy. Approved `vanished` packages are marked as gone. `approve`
publishes the feed only: a month's release that left the box out stays as it
is until the next image run.

### `renumber`: number packages again that came back lower

```console
$ tuxbox-release renumber --machine hd51 --run 20261202T030000Z
Fuer hd51 werden beim naechsten Lauf neu gebaut und neu nummeriert: neutrino
```

Use it when the run is held for `backwards` because a layer state was taken
back. It reads the recipe of each `backwards` package from the feed the run
kept and drops that recipe's objects from the shared-state cache, with
`bitbake -c cleansstate` in the machine's build container and the machine's
existing build configuration. The next run builds those recipes again, and
the PR service numbers them higher than before. Nothing is uploaded. Start
the next run by hand with `tuxbox-release run --packages-only` if you do not
want to wait. The log goes to `<work_root>/runs/<build id>/renumber-<m>.log`.

`renumber` acts only on the newest run that recorded a feed for the machine,
and only once per run; a second call prints
`Fuer hd51 ist der Lauf 20261202T030000Z schon neu nummeriert (neutrino); naechsten Lauf abwarten`.
It refuses the recipe that ships the kernel image unless you add
`--allow-kernel`: a new build of the kernel may differ from the image the line
started with, and the guard would then hold every later run for
`kernel-image-changed`, which cannot be approved in this line. It does not
help when the version itself was lowered; that needs a higher `PE`.

### `feed-rollback`: serve an earlier generation again

```console
$ tuxbox-release feed-rollback --machine hd51 --generation 20261101T030000Z
Feed von hd51 zurueckgedreht auf 20261101T030000Z (neue Generation 20261202T101500Z). Die naechste Freigabe fuer hd51 braucht "tuxbox-release approve".
```

`feed-rollback` publishes an earlier generation again, as a new generation and
without the guard. The feed store keeps the indexes of the newest 30
generations (`<work_root>/state/feed/<line>/<machine>/generations/`); the
target's package files must still be in the store, which keeps a superseded
file for `TUXBOX_FEED_KEEP_DAYS` days. The high-water table stays as it was.
A generation whose packages fail the checks of step 3 on the update address
or the key is refused before anything is published.

A rollback stops boxes that have not updated yet from getting the bad state.
Boxes that already did keep their newer packages, since the update does not
install lower versions. Later feeds are still guarded against those versions,
so the fix has to come with higher versions.

An image that was built with the packages you take back must not go out any
more. If an image run left its release open,
[`publish`](#publish-finish-a-release-that-a-run-left-open) refuses it from
then on, also when a later feed is online. `feed-rollback` names each such
release (`Warnung: das offene Release`); start a new image run for the month
then.

It is also the repair for a broken line. When a run reports
`Reparatur: tuxbox-release feed-rollback --machine hd51 --generation <Generation>`
or that the line is incomplete (`die Linie ist unvollstaendig`), roll back to
the last good generation.

### `publish`: finish a release that a run left open

```console
$ tuxbox-release publish --run 20261202T030000Z
Release v4.0.35.501-2026.12 des Laufs 20261202T030000Z wird fertiggestellt (7 Dateien, das kann dauern)
Release des Laufs 20261202T030000Z fertig: https://github.com/tuxbox-neutrino/images/releases/tag/v4.0.35.501-2026.12
```

Use it when an image run built everything but its release did not get out,
because GitHub failed for too long or because the run was stopped. The mail
of the run, `status` and the mail of `tuxbox-release deadman`, the alarm for a
month without a finished image run, name the complete command.

It takes the files the run kept in `<work_root>/artifacts/<build id>/images/`,
checks them against their `SHA256SUMS` and does the rest the way the run would
have: release notes, uploads, publishing and the copy below
`TUXBOX_ARCHIVE_ROOT`. A draft the run began is continued; the release of a run
with `--keep-draft` stays a draft unless somebody published it by hand in the
meantime. Nothing is built, and the feeds stay as they are. Afterwards the
month counts as finished. If the command fails, give it again. When only the
copy below `TUXBOX_ARCHIVE_ROOT` is missing, it makes just that.

It refuses the run

- when it stopped before it had anything to release; start a new image run;
- when a later run prepared a release: its images are newer. Finish that one.
  A later run that only left the published release as it is does not count;
- when the feed of a machine in the release was rolled back to a generation
  before the image's: the image has the packages that were taken back. Start a
  new image run;
- when one of the files is missing or was changed.

It ends with `Nichts geaendert:` and the reason

- when GitHub does not say what the release holds. Give the command again
  later;
- when the release is published already and has to stay as it is: it holds
  images of a machine that this run does not release, for example after a
  second run of the month, or this run had `--keep-draft` and the release
  holds files of another run. The month has its release then, and nothing is
  open any more.

## Cases you will meet

**A run that is used up.** `status` shows
`Lauf verbraucht, naechsten Lauf abwarten`, and `approve` refuses with
`Feed hd51: der Lauf 20261202T030000Z ist verbraucht; den naechsten Lauf abwarten`.
An approval holds only for the state the findings were judged against. When
the findings changed since the run, for example because another generation
went online in between, or when an `approve` was cut short in the middle of
its upload, the run can no longer be approved. Wait for the next run, or start
one with `tuxbox-release run --packages-only`; it is judged anew.

**An interrupted `approve`.** Give the same command again. The feed store
keeps a note of an approval from its start until it is finished; while one is
open, `status` adds `Freigabe des Laufs 20261202T030000Z nicht abgeschlossen`
to the machine's line. If the pointer was already switched, the command checks
what the line serves, finishes the record and removes the kept copy. If the
generation was uploaded completely but the pointer not switched, the command
checks the generation on the server once more, switches the pointer and
finishes. Only an upload that was cut short uses the run up:
`Feed hd51: die Generation 20261202T030000Z liegt nach einem abgebrochenen Versuch schon auf dem Server; den naechsten Lauf abwarten`.
A failure before the upload leaves nothing behind: the kept feed stays as
built, the next run is judged as if no approval had been given, and you can
give the same command again.

**An approval that is still open.** A run, an `approve` or a `feed-rollback`
that starts while an approval is open deals with it first. An approval that is
already online is finished before anything else is judged. While the line
cannot be read, a run and an `approve` stop with
`Feed hd51: die Freigabe des Laufs 20261202T030000Z ist nicht abgeschlossen und die Linie laesst sich nicht lesen`;
a rollback goes on.

**A held feed that is gone.** The message
`Feed hd51: der angehaltene Stand des Laufs 20261202T030000Z liegt nicht mehr vor; den naechsten Lauf abwarten`
means that a later packages-only run removed it, or that it was deleted by
hand. Approve a later run instead.

**The hold after a rollback.** After `feed-rollback`, every later run of the
machine is held with the finding `rolled-back`, whatever else it finds. The
hold is set before anything is published, so it stays when the rollback
fails. Approve the run whose state should go out next; that ends the hold.

**A rollback that stops on the served table.** `feed-rollback` compares the
table of published versions the line serves with its own. If the file on the
server is damaged in a way that still reads as a table, it stops, for example
with
`Feed hd51: a 1.1-r0 hat lokal und auf dem Server verschiedene Pruefsummen`.
Remove `highwater.json` from the generation the line serves on the feed
server and give the command again: it then warns
`Warnung: der Linie von hd51 fehlen Angaben (highwater.json fehlt); die Rueckdrehung nimmt, was der Feed-Zustand hat`
and works from the table of the build host.

## The PR database

`opkg` installs only higher versions, so every new build of a package must
get a higher revision than any published one. The *PR service* of BitBake
does that: it gives each new build of a recipe the next number in its
revision (the `N` in `r0.N`). One database numbers all machines of the
installation, and every build of the line must ask that same database. The
tool hands it to each build container when `TUXBOX_PR_AUTHORITY` is set.

The service counts per recipe, version, `PR` and package architecture. A
recipe change therefore needs no change to `PR`: if it changes the signature
of the packaging step, the build gets the next number of its count by
itself; if not, the package keeps its number. A version can still come out
lower than a published one: an earlier recipe state whose build comes back
from the shared-state cache keeps its old number (the `backwards` case
`renumber` handles); a recipe that moves to another package architecture
starts a new count at 0; and so does a new part in `PR`. If you change `PR`
of a recipe the feed already carries, raise a part it already has. A new
part, such as a first `PR:append` in a `.bbappend`, takes the place of the
counter, and the service starts a new count behind it: `r1.3.12` becomes
`r1.3.1.0` and up, a lower version, which the guard holds as `backwards`.
See `same-version-changed` under [the guard](#the-guard).

The database lives in `<work_root>/state/persist/prserv.sqlite3`. After the
builds of every run, the run copies it to
`<archive_root>/prserv/<build id>/prserv.sqlite3`; the newest 30 copies stay.

The database and the published feed belong together. Without the database,
revision numbers repeat. The rule: **a database that is replaced or restored
gets a new `TUXBOX_PR_AUTHORITY`.** If the database is lost or damaged,
restore the newest backup and give the setting a new value. Then:

- The name of the database is part of the signature of the step that asks
  for the numbers, so on the next run every recipe asks again. A recipe that
  builds against other recipes is built and packaged again, which takes much
  longer than usual, and gets a new number above every number handed out
  before. Restored from the newest backup, that is above every published
  version. A recipe that builds against nothing else (data packages, package
  groups, the kernel) keeps its version; its packages are written again with
  the same content.
- Most packages of the line change their version. The guard holds the run for
  `too-many-changes` (and `kernel-bound-changed` for changed packages that
  belong to the kernel); check it and approve it. The boxes then download the
  changed packages again.
- The line can go on only if the rebuilt kernel image comes out identical to
  the one the line started with. If it does not, the guard reports
  `kernel-image-changed`, which cannot be approved, and the line ends there.
- Never go on with an empty database: it counts from the bottom again, and the
  guard holds the packages as `backwards` or `same-version-changed`.

## The feed server

**Upload account.** The tool uploads with rsync over ssh and needs no shell
on the server: every change there is an rsync transfer. Restrict the
account's key with rrsync to the feed root and point `TUXBOX_FEED_DEST` at an
ssh host alias (`feed-host:`). rsync on the build host and on the server must
support `--mkpath` and `--fsync`, which the upload uses.

**Layout.** Below the feed root, each line has a directory:

```text
<line>/.gen/<machine>/<generation>/   one complete feed per generation
<line>/<machine>                      pointer: symbolic link to .gen/<machine>/<generation>
```

Each generation also carries `highwater.json` and `line.json`; `line.json`
names the generation, the line's kernel image digest and a rollback.

**Web server.** A static web server serves the feed root at
`TUXBOX_FEED_BASE_URL`, over HTTPS for the line. It must follow the pointer
link, answer `HEAD` requests with the file size in `Content-Length`, and not
redirect: the run refuses a redirect when it checks the feed. The tool checks
the certificate against the build host's trust store; the boxes check it too.

**Old generations.** The tool never deletes a generation directory on the
server. Unchanged files are hard links to the previous generation, so a new
generation costs only its new files. `TUXBOX_FEED_KEEP_DAYS` (default `60`)
sets how long a package file that the index no longer names stays in the
generations that follow, so a box that read an older index still finds its
files. If you remove old generations by hand, keep the one the pointer names.

**Old monthly feeds.** The tool writes only below `<line>/`. The feeds of the
monthly images from before the line (`<YYYY.MM>/<machine>/`) stay where they
are. Keep serving them over plain HTTP: the boxes flashed with those images
read them that way.

## Starting a line

1. **Publish the updater first.** The image takes `opkg-upgrade.sh` and
   `system-update` from the updater's repository when it is built, at the
   newest commit of its `master` branch
   (`meta-tuxbox/recipes-devtools/opkg/opkg_%.bbappend`). An image built
   before the updater is published carries the old one.
2. **Set the line** in the settings: `TUXBOX_FEED_LINE`, `TUXBOX_PR_AUTHORITY`,
   `TUXBOX_FEED_BASE_URL` and `TUXBOX_FEED_DEST`.
3. **Make a candidate run:** `tuxbox-release run --keep-draft`. It builds every
   machine and puts the line's feeds online, but leaves the GitHub release as
   a draft. If the month's release is published already under the same tag, it
   stays as it is and there is no draft; the mail of the run says so.
4. **Check on a box.** Flash the draft image onto a test box; without a draft,
   take it from `<work_root>/artifacts/<build id>/images/`. Check that
   `/etc/opkg/base-feeds.conf` names the line and that *System update* ends
   with `[OK]`.
5. **Publish** the draft release on GitHub. Without a draft, start
   `tuxbox-release run`: it builds again and puts its images into the
   published release.

Boxes flashed with an older monthly image have to be flashed once with an
image of the line; tell their owners.

## Good to know

- Packages of the shared CPU architecture are built separately for each
  machine. The same package can therefore carry a different revision on two
  machines. Each machine has a feed of its own, so this does no harm; never
  copy packages from one machine's feed into another's.
- A mirror in `TUXBOX_MIRRORS` must be another host's shared-state cache,
  never a copy of this host's own: it would hand back the packages that
  `renumber` removed.
