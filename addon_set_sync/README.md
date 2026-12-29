# Addon Set Sync

Carries your enabled Blender add-ons/extensions to another computer in one
file.

## Install and update

Download the ZIP from [GitHub Releases](https://github.com/oseanstudio/addon-set-sync/releases/latest).
In Blender, open **Preferences > Get Extensions > Install from Disk**,
select the ZIP, and enable **Addon Set Sync** if Blender hasn't enabled it.
Install this release once on each computer in the **User Default** repository.

**Update Addon Set Sync from GitHub** is on by default under **Sync options**.
The updater checks stable releases, verifies the GitHub release asset, and
installs an update after Blender closes. Once started, it can check in the
background during that login session. Existing sync pairings and preferences
live outside the package and are preserved. Blender must allow online access.
The first time after signing in, open Blender to start the updater if the
background sync service has not started it already.

Use **Check for Updates** above **Computer Sync** to check GitHub and install
an available release in the current Blender session. The button also works
when automatic updates are disabled. Scheduled updates still install
after Blender closes.

To publish another release, update the manifest and add-on version together,
commit the changes, and push a matching version tag such as `v1.2.5`. The GitHub
workflow packages the source and attaches the versioned ZIP to a stable
GitHub Release. Pushes without a release tag do not update installed copies.

## Tailscale Sync

Open Preferences > Add-ons > Addon Set Sync. Host and Client start off.
Save Preferences on each computer. Enable Blender's online access and keep
Blender open on both ends for pairing. Run one Host per computer.

On macOS, if you see “The Tailscale GUI failed to start” while Tailscale
is connected, update Addon Set Sync to 1.1.28 or later and restart Blender.
The add-on now requests command-line mode for both IP lookup and computer
discovery, including when you open Blender from the Dock.

On MEGAWORLD and XOX, **Sync while Blender is closed** enables the
background file sync service for Blender 5.3. The computers must be
awake, signed in, and connected to Tailscale. Approved Clients can
receive and install compatible files with Auto-install on. Manual
approvals, optional removals, enabled states, and preferences are
handled in Blender. Open Blender to start a new pairing.

Preferences open to **Computers**. Choose Host, Client, or both.
Use **Add Host** to pair with each upstream computer. Existing pairings carry
over from earlier versions. **Receiving from Hosts** lists each source and
its connection status. Select a Host to see its last sync, add-ons, and history.
**Sharing with Clients** shows approved Clients and incoming requests.
Use **Add Client** to preapprove a specific computer. Pairing finishes
automatically when that Client selects the same Host under **Add Host**.
The Host can cancel a preapproval before the Client connects.
**Needs Attention** collects approvals, incompatible packages, and restarts.
**Copy Diagnostics** copies versions, connection states and error categories,
without pairing keys, network addresses, file paths, or raw error messages.

**Sync activity** shows up to three recent changes above **Add-ons from Host**.
Expand it for the dated history and actions for the selected Host.
The first check sets a
baseline, and dated rows show when the Client detected later changes.
Expand a dated row to see each add-on's current status on this computer.
Use **Install** for a pending install and **Enable** to turn on an installed
add-on. Updates that need approval can also be approved from the same row.
While Blender is open, a popup lists the add-ons that just installed or
updated from a Host. Each row has an **Enable** or **Disable** button.
Turn off **Show a popup when add-ons arrive** in **Sync options** to keep
receiving add-ons without popups.
An enabled Python add-on is reloaded after a successful update while Blender
is open. Disabled add-ons stay disabled unless you sync enabled states.
Add-ons with compiled components can require a Blender restart.
Updating an add-on locally does not create a Host change.
**Sync options** contains the connection and sync
settings. On a Host, **Share only enabled add-ons** is off by default, so
disabled add-ons can sync too. Use **Import / Export** for portable add-on sets.

On a Client, **Connected** includes recent authenticated checks made by
Blender or the background sync service. The status stays current when the
background service owns the connection. After 90 seconds without a
successful check, it shows **Disconnected**.
Below **Last sync**, open **Add-ons from Host** for installed, ignored,
and incompatible counts, current versions, and available actions.
When two Hosts offer the same add-on, the Host that supplied or first matched
the installed copy keeps responsibility for it, even while offline.
Choose **Use This Host** beside an alternate offer to switch the source.
A different installed copy still needs approval before it is replaced.
An add-on offered by another configured Host is kept if its source removes it.

On a Host, open **Manage Client** and choose **History** beside a Client.
Clients running 1.1.9 or later report the last successful check and recent
file changes from this Host over the existing pairing, including background
syncs. The report includes times and add-on names by change type.
Click **Installed** beside a Client to browse its latest reported list of
user add-ons and their versions. This includes disabled add-ons and ones
installed independently of sync. Reports from a disconnected Client show
the inventory from its last successful sync.
Click **Missing** to see add-ons installed only on the Host and add-ons
installed only on the Client. The comparison uses add-on IDs and the
Client's latest complete inventory. It includes add-ons outside the
current sync selection. Clients need version 1.1.11 or later to report IDs,
and Hosts need version 1.1.12 or later to show both directions.

1. Turn on **Host** and select the other computer under **Add Client**.
2. On that Client, turn on **Client** and choose the Host under **Add Host**.
   The two selections complete the pairing. Only choose a Host you trust
   to supply executable code. Turn off automatic installs first if you
   want to approve each individual install.
3. For a Host that hasn't preapproved the Client, click **Pair with Host**.
   The Host can then click **Approve** or **Decline** within two minutes.
   Save Preferences to remember the pairing.

The computer list refreshes every 30 seconds. In **Sync options → Advanced
connections**, **Pair using a key instead**
lets you copy a key from the Host and paste it on the Client.
**Rotate Key** on the Host invalidates all existing pairings. If the
Client's Tailscale address changes, request pairing again.

### Paired computers

The lists show upstream Hosts and approved Clients separately.
**Connected** means a successful pairing or authenticated contact within
90 seconds. The status includes recent background checks. **Paused** means
the local role is off.
Clients paired before 1.1.3 appear on the Host after their next successful sync.

Click **Unpair** on the relevant row and confirm. On a Host this revokes
that Client's access, even while the Client is offline. A new approval
issues a fresh key. On a Client this clears the local key and asks the
Host to revoke access. If the Host is unreachable or running an older
version, remove the Client there too. Save Preferences on the Client.
Installed files and backups stay in place. A computer with both roles
can unpair one direction independently.

Under **Sync options**, enable **Share only enabled add-ons** on the Host to limit each Client's
selection to add-ons enabled on that Host. This also applies to **Sync All**.
Disabling an add-on on the Host leaves the Client's installed copy in place.
The background service uses the enabled list last recorded by Blender.
Save Blender Preferences to retain the option and enabled states.

On the Host, open **Manage Client → Add-ons** next to a Client in **Sharing with Clients**.
Click individual add-ons to change that Client's selection. **Sync All**
includes all current and future add-ons, which is the default. **Sync None**
clears every checkbox for that Client. An individual
selection includes only its checked add-ons. Turning an add-on off for a
Client leaves its installed copy in place and stops future updates to it.

On the Client, open **Add-ons from Host** after the first check with your
Host. Uncheck an add-on to keep the installed copy and skip future
installs, updates, removals, and synced settings for that add-on on this
computer. This also applies to background sync. Check the add-on again to
resume receiving changes. Your choices stay in effect if you switch Hosts.
You can also ignore add-ons and approve eligible changes directly from
**Sync activity**. Extensions installed from a Blender repository keep using
that repository for updates.

For a relay turn on both roles. Pair the Client section with the upstream
computer and approve downstream requests in the Host section. The relay
shares its installed set on the next check. Avoid connecting a chain back
into itself.

Normally the Client starts the connection. If the Client can’t start it but
the Host can, open **Advanced connections** on both machines. On the Host,
choose the Client and click **Connect to Client**. On the Client, turn on
**Have the Host start the connection** for the next Host you add, or switch
an existing Host to **Host starts the connection**. The Host still sends the
add-ons. If the Host is unlisted, use **Enter IP manually** before pairing.
For example, if MEGAWORLD hosts and XOX receives, use this option. In the
opposite direction use the defaults. Normal transfers use TCP 48762 and the
optional reverse connection uses TCP 48763. Neither requires public ports.

Each Host is normally checked about every 30 seconds, including retries after
disconnection. **Check Now** schedules an early check for all Hosts. Use an
individual Host's refresh button to check it early. The Host
shares installed user add-ons, including disabled ones. System add-ons and
Addon Set Sync itself are excluded. Review licensing and any private files
inside add-on directories before sharing. When an existing local copy differs
from the Host's version, review the replacement in **Sync activity**. An
approved copy can be older than the one installed locally.
The Client checks supported Blender versions, declared platforms and native
dependencies. Platform-specific builds may need a local installer. Enabled
Python add-ons reload automatically. Newly installed add-ons turn on by
default. Add-ons installed by the background service turn on when Blender
next opens. You can turn off **Enable newly installed add-ons** under
**Sync options**. Updates keep your existing enabled state. If you enable
**Match which add-ons are turned on or off**, the Host’s shared state takes
precedence.

Enable **Match which add-ons are turned on or off** and/or **Sync add-on settings** on both
ends if desired. Preference sync includes scalar numbers, booleans and
enums for enabled add-ons. Text, paths and password fields are excluded.
These options are independent of automatic package installation.

**Remove synced add-ons when the Host removes them** starts off. It only follows missing packages previously
published by this Host and installed by this Client, with unchanged code.
Updates and removals move the old copy into a timestamped directory in
`.addon-set-sync-backups` beside the original. With Blender closed, move
the current copy aside and copy the saved file or folder back to restore it.
**Open add-on backups** opens saved copies from Blender's
`scripts/addons` folder. **Open extension backups** opens saved copies
from its User Default extension repository.
The Host keeps package archives under its local configuration directory.

## Portable export

**Computer A (your usual machine)**

1. Enable *Addon Set Sync* (Preferences > Add-ons).
2. Check **Export Folder** under the Export button. It starts in Downloads.
   Type a different path or click **Browse** to choose a folder.
3. Press **Export Enabled Add-ons...** to open the save dialog in that folder.
   You can change the filename or folder there. The add-on remembers the
   folder used for your last successful export.

The zip contains:

- everything that is installed from an online repository (the official
  *extensions.blender.org* or any other remote repo) recorded as
  "download it again from there", and
- the actual files of everything that is **not** available on a repository
  (add-ons you installed from disk, your own scripts, disk-installed
  extensions), bundled inside the zip,
- this tool itself, plus (optionally) simple preference values of each
  add-on.

**Computer B (the new machine)**

1. Copy the zip over.
2. In Blender: **Preferences > Get Extensions > Install from Disk...**
   (or drag the zip into the preferences window) and pick the file.
3. That's it. The set applies itself automatically. If online access is
   disabled, Blender asks once for permission to download the official
   extensions.

You can also apply manually any time: **Preferences > Add-ons >
Addon Set Sync > Apply Addon Set Now**, or use **Import / Apply Addon
Set...** to open any exported zip.

## Notes

- Add-ons that ship with Blender itself are only recorded by module name and
  simply enabled on the other computer (nothing is copied for them).
- Re-applying a set is safe: anything already installed and enabled is
  skipped.
- The export restores simple preference values (numbers, strings, toggles).
  This can include API keys if an add-on stores them in its preferences;
  disable **Include add-on preferences** before exporting if you share the
  file with someone else.
- Requires Blender 4.2 or newer (the extensions system).

## Files

- `__init__.py` / `common.py` / `exporter.py` / `importer.py` - the add-on.
- `data/` - only exists inside exported zips (created at export time).
