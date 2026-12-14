# Tuxbox-OS Builder

Optional WebDAV mounts: [davfs2 setup and migration](docs/DAVFS2.md).

Deutsch: [README.de.md](README.de.md)

Build Tuxbox-Neutrino images with a Yocto/OpenEmbedded based workflow.
This repository is the orchestrator around pinned layer submodules.
Default commands are safe and reproducible.

## I want to …

| … | → |
|---|---|
| build an image for the first time | [Start here](#start-here-first-build) (4 commands) |
| build and update day to day | [Daily workflow](#daily-workflow-safe-default) |
| know which box I can build | [Choose a machine](#choose-a-machine) |
| find the image I just built | [Where build outputs appear](#where-build-outputs-appear) |
| supply my box with packages | [Local IPK feed](#local-ipk-feed) |
| keep a box with a released image up to date | [Package feed of a version line](docs/PACKAGE_FEED.md) |
| test Online Flash locally | [Local image server](#local-image-server-for-online-flash) |
| go deeper | [Documentation map](#documentation-map) |

<details>
<summary><b>All sections</b></summary>

- [Start Here (First Build)](#start-here-first-build)
- [Daily Workflow (Safe Default)](#daily-workflow-safe-default)
- [Choose A Machine](#choose-a-machine)
- [Where Build Outputs Appear](#where-build-outputs-appear)
- [Updating: Users Vs Developers](#updating-users-vs-developers) — [for users](#for-users-make-update-safe-default) · [for developers](#for-developers-make-update-upstream)
- [Experimental: Toaster Frontend](#experimental-toaster-frontend)
- [Local IPK Feed](#local-ipk-feed)
- [Local Image Server For Online Flash](#local-image-server-for-online-flash)
- [Image Portal Feed Workflow](#image-portal-feed-workflow)
- [Documentation Map](#documentation-map)
- [Need The German Version?](#need-the-german-version)

</details>

## Start Here (First Build)

If you want the fastest path, copy/paste this block:

```bash
git clone --recurse-submodules https://github.com/tuxbox-neutrino/build-environment.git
cd build-environment
make check
make update
make image MACHINE=hd51 MACHINEBUILD=mutant51
```

What this does:

1. Clones the repository including submodules.
2. Checks host dependencies.
3. Runs the safe two-phase sync for the repository and pinned submodule
   commits (`make update`, safe default).
4. Builds your first image and prepares a local IPK feed for it.

Fastboot machines such as HD60 include the reduced STB Lua runtime bundle by
default in the image. That keeps safe runtime tools such as `stb-startup`,
`stb-log`, and `stb-shell`, while legacy flash, backup, restore, and image-move
plugins stay available as optional packages until the Neutrino Flashmanager
integration is ready. Multiboot platforms with STARTUP slot switching, such as
the HD51 family and H7, include the standalone `stb-startup` plugin even when
they are not marked with the OE-A `fastboot` feature. All images also install
`logoupdater` and the Neutrino `mediathek` plugin by default. The standard
runtime now also includes the yWeb helper tools for OSD screenshots and
AutoMount (`grab`, `fbshot`, and `autofs`/`automount`). Settings backup for
future flash workflows comes from Neutrino's `backup.sh` with
`/etc/neutrino/config/tobackup.conf`; `etckeeper` stays available as an optional
extra-tool/feed package instead of being installed by default.

If `make check` reports missing packages, use the dependency section in
[docs/QUICKSTART.md](docs/QUICKSTART.md).

## Daily Workflow (Safe Default)

```bash
# Get latest top-level changes and pinned submodules
make update

# Build image (reuses existing config)
make image MACHINE=hd51 MACHINEBUILD=mutant51

# Show the feed URL that is embedded in new images
make feed-server-url MACHINE=hd51

# Optional: serve the latest image for local Online Flash tests
make image-server-start MACHINE=hd51 MACHINEBUILD=mutant51

# Optional: clean build artifacts but keep shared caches
make clean
```

> `make clean` removes `builds/<machine>/tmp` only; the shared sstate-cache
> stays so rebuilds are fast. As a side effect, `tmp/deploy` can be repopulated
> from sstate with the original build timestamps, which can look like an old
> package reappeared. To force a fresh build of a single recipe, bypass sstate
> for that recipe:
>
> ```bash
> make bb TARGET=neutrino BB_TASK=cleansstate
> make image MACHINE=hd51 MACHINEBUILD=mutant51
> ```

Useful variants:

```bash
# Same safe behavior as make update
make sync

# Skip large submodules when syncing
make sync SYNC_EXCLUDE="meta-coolstream meta-tuxbox-toolchain"
```

## Choose A Machine

```bash
make list-machines
make machine-info MACHINE=hd51
```

For many devices `MACHINEBUILD` equals `MACHINE`.
Use `make machine-info` to confirm machine-specific values.

## Where Build Outputs Appear

Default image output paths are:

- `builds/<machine>/tmp/deploy/images/<machine>/`

Example for `hd51`:

- `builds/hd51/tmp/deploy/images/hd51/`

Shared BitBake/User configuration lives in `builds/conf`. The generated
`builds/<machine>/conf/local.conf` files are thin machine entrypoints that set
`MACHINE`, `MACHINEBUILD`, `TMPDIR`, and image identity, then include the shared
config and `builds/<machine>/conf/local.conf.<machine>.inc`. Shared local
layers, including the central devtool workspace, stay in
`builds/conf/bblayers.conf.user.inc`.

Images also carry the licence texts of their software under
`/usr/share/licenses/`. How to check this and how to build without them:
[Licence texts in the image](docs/QUICKSTART.md#licence-texts-in-the-image).

## Updating: Users Vs Developers

### For users: `make update` (safe default)

```bash
make update
```

This checks out the **pinned submodule commits** that have been tested together.
It first fast-forwards only the top-level repo, syncs submodule URLs, updates
submodules explicitly to the pinned tested revisions, and runs the local config
migration helper. Legacy shared configs such as `build/conf` are backed up and
migrated to the shared `builds/conf` plus thin `builds/<machine>/conf`
entrypoints when safe.

If `make update` still stops, the usual remaining reason is local state inside
a submodule, for example local commits or uncommitted changes. Resolve that
local divergence first, then run `make update` again.

A submodule branch holding commits that exist neither at the pin nor on its
remote is never moved. The submodule is left detached at the pinned commit and
the branch keeps your unpushed work, with a note telling you so. Push the layer
and bump the pin, or check the branch out again with
`git -C <submodule> checkout <branch>`. A branch that merely ran ahead through
`make update-upstream` is already published and is moved back as usual.

### For developers: `make update-upstream`

```bash
make update-upstream
```

This moves all submodules to the **latest commit** on their tracking branch
(e.g. `kirkstone` for Poky/meta-openembedded, `5.1` for OE-Alliance,
`master` for meta-neutrino/meta-tuxbox). The code is still on the same Yocto
release, but you get the newest patches and changes from upstream. **This can
break your build** because the combination has not been tested yet.

After `update-upstream`, test your build. If everything works, pin the new
state for other users:

```bash
git add poky oe-alliance meta-openembedded meta-neutrino meta-tuxbox
git commit -m "chore (deps): pin submodules to latest tracked branches"
```

General pin policy:
- During active development on a Yocto line, local work may follow the current
  upstream tracking branches.
- Only pin submodule updates when you publish a validated shared state, a
  maintenance update, or a release.
- Release states such as a final Kirkstone build keep explicit stable pins. If
  later fixes, security updates, or other maintenance are needed, update those
  pins deliberately after validation.

**Important for developers:**
- If you find a bug or want to propose a change, please open an
  [Issue](https://github.com/tuxbox-neutrino/build-environment/issues) or
  submit a [Pull Request](https://github.com/tuxbox-neutrino/build-environment/pulls).
- Do not push untested submodule pins to `master`.

If you ran `update-upstream` by mistake, return to the safe pinned state:

```bash
make update
```

## Experimental: Toaster Frontend

Toaster support is available, but currently marked experimental and not part of
the default recommended workflow.

Use the dedicated guide:

- [Toaster (Experimental)](docs/TOASTER_EXPERIMENTAL.md)

Import an existing local build directory into Toaster:

```bash
make toaster-import-build
```

Defaults:
- `TOASTER_IMPORT_NAME=$(DISTRO)-build`
- `TOASTER_IMPORT_PATH=$(TOASTER_BUILD_DIR)`

## Local IPK Feed

`make image` and `make feeds` publish the current `deploy/ipk` tree under
`feed-server/www/<MACHINE>/ipk` and start a small static HTTP server. The
generated image feed config points to:

```text
http://<host-ip>:33333/<MACHINE>/ipk
```

Inside the image, run:

```bash
opkg update
opkg install <package>
```

Useful commands:

```bash
make feed-server-url MACHINE=hd60
make feed-server-urls
make feed-server-start-all
make feed-server-status
make feed-server-stop
```

`lighttpd` is used when installed; otherwise the builder falls back to
`python3 -m http.server`. Allow TCP port `33333` through the host firewall if
the box should reach the feed from your LAN.

To use a public feed instead, override the URL in the central user/site config
`builds/conf/local.conf`:

```conf
IPK_FEED_SERVER = "http://feeds.example.org/tuxbox/${MACHINE}/ipk"
```

To disable the automatic local feed default for a build:

```bash
make image MACHINE=hd60 LOCAL_FEED=0
```

Released images do not use this local feed. The release tool
`automation/tuxbox-release` publishes one continuous package feed per version
line, over HTTPS at `<TUXBOX_FEED_BASE_URL>/<line>/<MACHINE>`. A box flashed
with an image of the line keeps itself current from that feed, and the
monthly image is a snapshot of it. A guard holds a machine's feed when its
packages could leave boxes behind. How it works, its settings and the
operator's commands: [Package feed of a version line](docs/PACKAGE_FEED.md).

## Local Image Server For Online Flash

The IPK feed above is for package installation with `opkg`. For Online Flash
tests you need the image artifacts and the `online-update` PHP service. The
builder wraps that in `image-server-*` commands:

```bash
make image-server-stage MACHINE=h7 MACHINEBUILD=zgemmah7
make image-server-start MACHINE=h7 MACHINEBUILD=zgemmah7
make image-server-url MACHINE=h7 MACHINEBUILD=zgemmah7
```

Default URL shape:

```text
http://<host-ip>:33334/feed/<channel>/<imagedir>
```

For new local builds, `make config`/`make image` write the local image base URL
and the service key to `builds/<machine>/conf/local-image-server.inc`, so
`/etc/image-version` contains `http://<host-ip>:33334/feed/...` and a working
`image_service_key` by default. The key is generated once, stored in
`image-server/service-key` (`make image-server-key` shows it, `KEY=…` sets it)
and accepted by the local server as its opt-in local service key — the same
value on both sides, no manual pairing. The documented example value
`LOCAL_SERVICE_KEY` and X-only placeholders never authenticate. Use the
settings block printed by `make image-server-url` to verify the effective
values or to copy manual fallback settings into an older image. The
separate `admin webif` line is opened in a browser and is for operators only.
Neutrino does not read it and it is not used for Flash downloads. Logs are
written below `image-server/logs/`.

For public image servers, override the local default in
`builds/conf/local.conf`:

```conf
TUXBOX_IMAGE_UPDATE_BASE_URL = "https://images.example.org/feed"
TUXBOX_SERVICE_KEY = "public-update-service-key"
```

Use `LOCAL_IMAGE_SERVER=0` when you want config generation to leave the image
update URL to distro/site defaults.

## Image Portal Feed Workflow

The `portal-*` commands are the technical production path for building a
catalog and syncing it to a real server. For local tests prefer
`image-server-*`; it stages with a local artifact URL and starts the PHP
service for you.

Build portal feed stage and `catalog.json` from the latest machine deploy:

```bash
make portal-catalog MACHINE=hd60 MACHINEBUILD=ax60 \
  PORTAL_ARTIFACT_BASE_URL=https://images.tuxbox-neutrino.org/feed
```

Sync the generated feed directory to a portal host:

```bash
make portal-sync \
  PORTAL_SYNC_DEST=user@host:/srv/tuxbox/feed \
  PORTAL_SYNC_DRYRUN=0
```

## Documentation Map

Read in this order:

1. [Detailed Quickstart](docs/QUICKSTART.md)
2. [Layers and Submodules](docs/SUBMODULES.md)
3. [Glossary (Yocto/OE terms)](docs/GLOSSARY.md)

Then continue with topic docs:

- [Architecture](docs/ARCHITECTURE.md)
- [Image Portal Beginner Guide](docs/IMAGE_PORTAL_BEGINNER_GUIDE.md)
- [QEMU usage](docs/QEMU.md)
- [Hardware integration](docs/HARDWARE_INTEGRATION.md)
- [Image version contract](docs/IMAGE_VERSION_CONTRACT.md)
- [Package feed of a version line](docs/PACKAGE_FEED.md)
- [Toaster (Experimental)](docs/TOASTER_EXPERIMENTAL.md)

## Need The German Version?

- [README.de.md](README.de.md)
- [QUICKSTART (DE)](docs/de/QUICKSTART.md)
- [SUBMODULES (DE)](docs/de/SUBMODULES.md)
- [GLOSSARY (DE)](docs/de/GLOSSARY.md)
- [IMAGE PORTAL BEGINNER GUIDE (DE)](docs/de/IMAGE_PORTAL_BEGINNER_GUIDE.md)
- [IMAGE VERSION CONTRACT (DE)](docs/de/IMAGE_VERSION_CONTRACT.md)
- [PACKAGE FEED (DE)](docs/de/PACKAGE_FEED.md)
- [TOASTER (DE, Experimental)](docs/de/TOASTER_EXPERIMENTAL.md)
