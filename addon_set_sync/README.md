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
commit the changes, and push a matching version tag such as `v1.1.34`. The GitHub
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
An unpaired Client gets one Host picker and a Pair button. Paired computers
and their connection status appear below. Client management actions are
grouped under **Manage Client**. Expand **Sync activity** for changes
detected on the current Host and related notices. The first check sets a
baseline, and dated rows show when the Client detected later changes.
Expand a dated row to see each add-on's current status on this computer.
Use **Install** for a pending install and **Enable** to turn on an installed
add-on. Updates that need approval can also be approved from the same row.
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
Below **Last sync**, open **Add-ons from Host** to see the add-ons Sync installed or updated
and the other add-ons offered by that Host. Recent deliveries include the
received version and time. Earlier copies use the existing sync records.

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

1. Turn on **Host** and keep the Addon Set Sync preferences open.
2. On the other computer, turn on **Client**, choose the **Host computer**
   from the dropdown and click **Pair with Host**. Only choose a Host
   you trust to supply executable code. Auto-install starts on. Turn it
   off first if you want to approve each installation.
3. On the Host check the requesting computer's name and Tailscale address.
   Click **Approve** within two minutes or **Decline**. The Client gets a
   device-specific key over Tailscale and starts syncing. Save Preferences
   on both computers to remember the pairing.

The computer list refreshes every 30 seconds. **Pair using a key instead**
lets you copy a key from the Host and paste it on the Client.
**Rotate Key** on the Host invalidates all existing pairings. If the
Client's Tailscale address changes, request pairing again.

### Paired computers

The list shows your upstream Host and each approved Client separately.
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

On the Host, open **Add-ons** next to a Client in **Paired computers**.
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

Normally leave **Connect to Client** set to **None**. If only the Host can initiate
connections, choose the Client there and enable **Accept
connection from Host** on that Client. Select the Host on the Client as well.
If unlisted, use **Enter IP manually** before requesting pairing.
For example, if MEGAWORLD hosts and XOX receives, use this option. In the
opposite direction use the defaults. Normal transfers use TCP 48762 and the
optional reverse connection uses TCP 48763. Neither requires public ports.

Checks run every 30 seconds after the previous check finishes, including
retries after disconnection. **Check Now** runs an early check. The Host
shares installed user add-ons, including disabled ones. System add-ons and
Addon Set Sync itself are excluded. Review licensing and any private files
inside add-on directories before sharing. When an existing local copy differs
from the Host's version, review the replacement in **Sync activity**. An
approved copy can be older than the one installed locally.
The Client checks supported Blender versions, declared platforms and native
dependencies. Platform-specific builds may need a local installer. Restart
Blender after file changes to reload code. New add-ons start disabled unless
enabled-state sync is on.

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
