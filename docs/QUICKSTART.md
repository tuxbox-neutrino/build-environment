# Tuxbox-OS Quickstart (Detailed)

Optional WebDAV support is available as a separate package: [davfs2 setup](DAVFS2.md).

Deutsch: [de/QUICKSTART.md](de/QUICKSTART.md)

This guide is for your first successful build with safe defaults.
If you want the shortest path, start in [../README.md](../README.md) and come
back here for details.

Key terms in this page are explained in the
[Glossary](GLOSSARY.md) (for example:
[submodule](GLOSSARY.md#submodule),
[pinning](GLOSSARY.md#pinning),
[MACHINE](GLOSSARY.md#machine),
[MACHINEBUILD](GLOSSARY.md#machinebuild)).

## 1. Host Requirements

Supported host systems:

- Debian 11/12/13
- Ubuntu 20.04/22.04 LTS
- LMDE 7 (Linux Mint Debian Edition, Trixie-based)

Minimum tools:

- `bash`, `git`, `python3`
- Build toolchain packages from the next section

## 2. Install Dependencies

### Debian/Ubuntu

```bash
sudo apt update
sudo apt install -y gawk wget git diffstat unzip texinfo \
  gcc g++ build-essential chrpath socat cpio python3 python3-pip \
  python3-pexpect xz-utils debianutils iputils-ping python3-git \
  python3-jinja2 python3-subunit zstd lz4 file locales libacl1 curl \
  luajit
```

For 32-bit target builds on a 64-bit host (for example `armhf` machines such as
HD60/HD61):

```bash
sudo apt install -y gcc-multilib g++-multilib libc6-dev-i386
```

`make check` verifies this with a real `gcc -m32` and `g++ -m32` compile test.

Optional but recommended locale check:

```bash
locale | grep -E 'LANG=|LC_ALL='
```

If needed:

```bash
sudo dpkg-reconfigure locales
```

## 3. Clone And Prepare Sources

Fresh clone (recommended):

```bash
git clone --recurse-submodules https://github.com/tuxbox-neutrino/build-environment.git
cd build-environment
```

If you already cloned without submodules:

```bash
git submodule update --init --recursive
```

If you have access to private GitHub submodules and want SSH instead of HTTPS:

```bash
git config --global url."git@github.com:".insteadOf "https://github.com/"
```

Default STB flash workflows back up settings via Neutrino's `backup.sh` and
`/etc/neutrino/config/tobackup.conf`. `etckeeper` is kept as an optional extra
tool for feed installation and is no longer part of the default image payload.
The default runtime set also includes the Neutrino `mediathek` plugin.

## 4. Verify Host And Sync Safe Defaults

```bash
make check
make update
```

What `make update` does:

- Pulls top-level repository changes without recursively fetching submodules.
- Syncs submodule URLs from `.gitmodules`.
- Checks out pinned submodule commits (safe/reproducible).

Why this matters:

- The top-level pull no longer tries to recurse into submodules mid-update, so
  transient pin changes from another host are handled more reliably.
- If `make update` still stops, check for local commits or uncommitted changes
  inside a submodule. The safe sync will not overwrite that local state.

## 5. Choose Machine Values

List available machines:

```bash
make list-machines
```

Inspect one machine:

```bash
make machine-info MACHINE=hd51
```

If your machine needs a specific `MACHINEBUILD`, `make machine-info` will show
it. On many machines, `MACHINEBUILD` equals `MACHINE`.

## 6. Build Your First Image

### Known-good starter examples

```bash
# GFutures HD51
make image MACHINE=hd51 MACHINEBUILD=mutant51

# GFutures HD60
make image MACHINE=hd60 MACHINEBUILD=mutant60

# Zgemma H7
make image MACHINE=zgemmah7 MACHINEBUILD=zgemmah7
```

Fastboot machines such as HD60 install the reduced STB Lua runtime bundle by
default in the image. That includes `stb-startup`, `stb-log`, and `stb-shell`;
legacy flash, backup, restore, and image-move plugins stay optional until the
Neutrino Flashmanager integration is ready. Multiboot platforms with STARTUP
slot switching, such as the HD51 family and H7, install the standalone
`stb-startup` plugin even when they are not marked with the OE-A `fastboot`
feature. All images also install `logoupdater` with its required runtime helper
tools by default. The default runtime also ships the yWeb helpers for OSD
screenshots and AutoMount (`grab`, `fbshot`, and `autofs`/`automount`).

If you only want to generate configuration first:

```bash
make config MACHINE=hd51 MACHINEBUILD=mutant51
make show-config MACHINE=hd51
```

## 7. Find Build Artifacts

Image artifacts are typically here:

- `builds/<machine>/tmp/deploy/images/<machine>/`

Example:

```bash
ls -lah builds/hd51/tmp/deploy/images/hd51
```

Shared config is under `builds/conf`. The generated
`builds/<machine>/conf/local.conf` is only a machine entrypoint. Put global
user/site settings in `builds/conf/local.conf`; the builder creates this file
only when it is missing and does not overwrite it later. Keep machine-only
tweaks in `builds/<machine>/conf/local.conf.<machine>.inc`. Keep shared local
layers and the central devtool workspace in `builds/conf/bblayers.conf.user.inc`.

### Licence texts in the image

Images carry the licence texts of the software they contain, one directory per
recipe under `/usr/share/licenses/` (about 8 MiB for an H7 image). Every recipe
that builds packages also builds a `<recipe>-lic` package for the feed. When a
recipe's main package gets a Debian library name, its licence package follows
it, for example `libc6-lic` for `glibc`.

To check an image, count the licence packages in its manifest:

```bash
grep -c -- '-lic ' builds/hd51/tmp/deploy/images/hd51/tuxbox-image-hd51.manifest
```

`0` means that the image has no licence packages.

To build without them, add this line to `builds/conf/local.conf`:

```conf
LICENSE_CREATE_PACKAGE = "0"
```

Images then contain no `-lic` packages. Licence files that come with the
packages themselves stay, for example those of the firmware in `/lib/firmware/`.
The first build after you change this setting packages every recipe again and
can take as long as a full build, unless the shared state cache already holds a
build with the same setting. `-lic` packages that are already in
`builds/<machine>/tmp/deploy/ipk/` stay there until their recipe is packaged
again, and `make feeds` adds them to the feed index with the other packages.

## 8. Daily Workflow (Safe)

```bash
# Update top-level repo + pinned submodules
make update

# Build image
make image MACHINE=hd51 MACHINEBUILD=mutant51

# Build package feeds
make feeds MACHINE=hd51 MACHINEBUILD=mutant51

# Show the local feed URL embedded in new images
make feed-server-url MACHINE=hd51

# Clean build artifacts (keeps caches)
make clean
```

`make clean` deletes `builds/<machine>/tmp` only; the shared sstate-cache stays.
That keeps incremental rebuilds fast, but `tmp/deploy` may be repopulated from
sstate with the original build timestamps, which can look like an old package
reappeared. To force a fresh build of one recipe, bypass sstate for it:

```bash
make bb TARGET=neutrino BB_TASK=cleansstate
make image MACHINE=hd51 MACHINEBUILD=mutant51
```

Release builds (`DISTRO_TYPE=release`, the default) empty the work directory
of each recipe under `builds/<machine>/tmp/work` once the recipe is built; its
task logs (`temp`) stay. The tuxbox distro inherits `rm_work` for that, which
keeps `tmp` small. `DISTRO_TYPE=development` keeps all work directories;
kernel recipes, `base-files` and every recipe built from `EXTERNALSRC`,
`devtool` included, keep theirs in any case. A recipe whose work directory was
emptied and that has to be built again starts over: it unpacks, patches and
configures again. To keep the work directory of recipes you want to look into
after the build, add them to `builds/conf/local.conf`:

```conf
RM_WORK_EXCLUDE += "neutrino libstb-hal"
```

Optional sync variant:

```bash
make sync SYNC_EXCLUDE="meta-coolstream meta-tuxbox-toolchain"
```

## 9. Local IPK Feed

By default, `make image` and `make feeds` publish the generated IPK feed and
start a static HTTP server below `feed-server/`.

Default feed URL:

```text
http://<host-ip>:33333/<MACHINE>/ipk
```

The image gets this URL through `/etc/opkg/base-feeds.conf`, so a freshly
flashed box can use the packages immediately:

```bash
opkg update
opkg install <package>
```

Useful host commands:

```bash
make feed-server-url MACHINE=hd60
make feed-server-urls
make feed-server-start-all
make feed-server-status
make feed-server-stop
```

`lighttpd` is optional. If it is not installed, the builder uses
`python3 -m http.server`. Open TCP port `33333` in the host firewall if the
box should reach the feed from the LAN.

Override the feed URL for public feeds in `builds/conf/local.conf`:

```conf
IPK_FEED_SERVER = "http://feeds.example.org/tuxbox/${MACHINE}/ipk"
```

Disable the automatic local feed default when needed:

```bash
make image MACHINE=hd60 LOCAL_FEED=0
```

Released images use a different feed. The release tool
`automation/tuxbox-release` publishes one continuous package feed per version
line over HTTPS, at `<TUXBOX_FEED_BASE_URL>/<line>/<MACHINE>`, and writes that
URL into its images; boxes of the line keep themselves current from it. How
the line works, its settings and the operator's commands:
[Package feed of a version line](PACKAGE_FEED.md).

## 10. Local Image Server For Online Flash

The IPK feed on port `33333` is for packages. Online Flash uses image files,
`manifest.json`, and the `online-update` PHP service. For a local test, run:

```bash
make image MACHINE=h7 MACHINEBUILD=zgemmah7
make image-server-start MACHINE=h7 MACHINEBUILD=zgemmah7
make image-server-url MACHINE=h7 MACHINEBUILD=zgemmah7
```

`make image-server-start` first stages the latest image into `portal-feed/`,
then starts the PHP service on port `33334`. It uses the real `/feed/...`
handler, so manifest lookup, service-key handling, and Range downloads are
tested like they are in Neutrino.

For new local builds, `make config`/`make image` write the local image base URL
to `builds/<machine>/conf/local-image-server.inc`. The generated
`/etc/image-version` therefore contains the matching
`http://<host-ip>:33334/feed/...` update URL by default.

`make image-server-url` shows the effective Neutrino values and is useful for
checking older images or manual fallback settings:

```text
image_update_url=http://<host-ip>:33334/feed/release/zgemmah7
image_manifest_file=manifest.json
image_service_key=<generated key>
```

The service key is generated once and stored in `image-server/service-key`
(`make image-server-key` shows it, `make image-server-key KEY=…` sets your
own). `make config` bakes the same value into new images and the local server
accepts it as its opt-in local service key — both sides stay paired
automatically. A `TUXBOX_SERVICE_KEY` you assign in your conf files wins; the
builder follows it. The old example value `LOCAL_SERVICE_KEY` and X-only
placeholders never authenticate: boxes flashed from older images send exactly
those and get 403 — either set `image_service_key=<generated key>` in
`/etc/image-version` on the box (Neutrino re-reads it whenever "Online
update" starts) or rebuild after `make config`.

Below the settings block the output also prints an
`admin webif: http://<host-ip>:33334/admin/` line. That URL is opened in a
browser and is meant for operators and diagnostics only — Neutrino does not
read it and it is not used for manifest or ZIP downloads. The first login uses
the user `admin` with the generated initial password from the server log (also
stored in `initial-admin-password` next to `users.json` until the forced first
change); `IMAGE_PORTAL_ADMIN_BOOTSTRAP_PASSWORD` pins it for local setups. The
admin state lives under `image-server/run/admin/`; delete
`image-server/run/admin/users.json` to reset it. Server logs are below
`image-server/logs/`.

Useful commands:

```bash
make image-server-stage MACHINE=h7 MACHINEBUILD=zgemmah7
make image-server-status
make image-server-stop
```

## 11. Optional: Toaster Web Frontend

This integration is currently experimental.

Use the dedicated guide:

- [Toaster (Experimental)](TOASTER_EXPERIMENTAL.md)

For existing builds, you can import your current build dir into Toaster:

```bash
make toaster-import-build
```

Defaults:
- `TOASTER_IMPORT_NAME=$(DISTRO)-build`
- `TOASTER_IMPORT_PATH=$(TOASTER_BUILD_DIR)`

## 12. Updating: Users Vs Developers

### For users: stay on `make update`

`make update` always checks out the **pinned submodule commits** — a tested,
stable combination. It updates the top-level repo first and then applies the
pinned submodule state explicitly, which is more robust when multiple hosts
or workstations sync at different times. Your build is
reproducible. This is the only update command you need as a user.

### For developers: `make update-upstream`

```bash
make update-upstream
```

This moves all submodules to the **latest commit** on their tracking branch
(e.g. `kirkstone` for Poky/meta-openembedded, `5.1` for OE-Alliance,
`master` for meta-neutrino/meta-tuxbox). You stay on the same Yocto release,
but get the newest upstream patches.

**Warning:** This can break your build because the new combination has not
been tested. Only use this if you intend to test and update the pins.

After a successful build, pin the new state:

```bash
git add poky oe-alliance meta-openembedded meta-neutrino meta-tuxbox
git commit -m "chore (deps): pin submodules to latest tracked branches"
```

General pin policy:
- During active development, it is acceptable to work locally on the current
  upstream tracking heads of the active Yocto line.
- Update the recorded pins only when you have a validated shared state,
  maintenance fix set, or release candidate.
- Once a Kirkstone release is cut, keep those pins stable and move them only
  through deliberate, validated maintenance updates.

To return to the safe pinned state at any time:

```bash
make update
```

### Contributing

If you find a bug or want to propose a change:

- Open an [Issue](https://github.com/tuxbox-neutrino/build-environment/issues)
  to report problems or suggest improvements.
- Submit a [Pull Request](https://github.com/tuxbox-neutrino/build-environment/pulls)
  for code changes. Please test your changes before submitting.
- Do not push untested submodule pins to `master`.

## 13. Troubleshooting (Quick)

### "No space left on device"

```bash
df -h
make clean
```

### Missing host package or tool

```bash
make check
```

### Submodule state looks wrong

```bash
make update
```

If that does not fix it, inspect the submodules for local commits or
uncommitted changes:

```bash
git submodule foreach --recursive 'git status --short --branch'
```

### basehash mismatch in `do_image_hdfastboot8gb`

```bash
bitbake hdf-toolbox-image -c cleanall
make image MACHINE=hdfastboot8gb MACHINEBUILD=hdfastboot8gb
```

### Webmin on the box is not reachable (port 10000)

Webmin is not part of the image. Images with systemd have it in their package
feed, so you install it afterwards: in Neutrino's package manager, or on the
box.

Webmin brings the Neutrino plugin `webmin-setup`. It sets start, autostart
and port of Webmin from Neutrino's network settings. Webmin works without it,
so you can remove the plugin on its own; removing Webmin removes the plugin as
well. The package manager handles the plugin together with Webmin. On the
shell, the images install no recommended packages, so a short job installs the
plugin a few seconds after `opkg install webmin` has finished; its log is
`journalctl -u webmin-setup-install`.

```bash
opkg update
opkg install webmin
```

opkg counts a recommendation as a dependency when it removes a package: on the
shell, remove the plugin alone with `opkg remove --force-depends webmin-setup`.
An update of Webmin does not bring it back. `opkg remove webmin` refuses while
the plugin is installed. With the `--force-depends` it suggests, a job removes
the plugin a few seconds later (`journalctl -u webmin-setup-remove`). Remove
Webmin with its plugin, then the modules it leaves behind:

```bash
opkg remove --force-removal-of-dependent-packages --autoremove webmin
opkg-autoremove
```

Webmin ships **disabled on purpose**: the recipe sets
`SYSTEMD_AUTO_ENABLE = "disable"`, which generates
`/lib/systemd/system-preset/98-webmin.preset` with `disable webmin.service`.
Installing the package therefore neither starts the service nor enables it for
the next boot, and port 10000 refuses connections.

Enable it on the box:

```bash
systemctl enable --now webmin
netstat -tlnp | grep 10000
```

Then open `http://<box-ip>:10000` (QEMU images use port `10001`, see
[QEMU](QEMU.md#webmin)).

The package ships the default login `admin` / `password`, and Webmin serves
plain HTTP (`ssl=0`). Change the password right after enabling the service:

```bash
/usr/libexec/webmin/changepass.pl /etc/webmin admin '<new-password>'
systemctl restart webmin
```

Webmin and the symlink of `systemctl enable` live on the rootfs: an online
update via opkg keeps both, a full image flash replaces the rootfs and you have
to install and enable Webmin again.

## 14. Where To Go Next

- [Layers and Submodules](SUBMODULES.md)
- [Architecture](ARCHITECTURE.md)
- [QEMU](QEMU.md)
- [Hardware Integration](HARDWARE_INTEGRATION.md)
- [Image Version Contract](IMAGE_VERSION_CONTRACT.md)
- [Glossary](GLOSSARY.md)

German docs:

- [Quickstart (DE)](de/QUICKSTART.md)
- [Submodules (DE)](de/SUBMODULES.md)
- [Glossary (DE)](de/GLOSSARY.md)
- [Toaster (DE, Experimental)](de/TOASTER_EXPERIMENTAL.md)
