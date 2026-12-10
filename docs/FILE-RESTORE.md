# Getting files back from a backup

Each site can have a **Bootfact Operator Desktop**: a Linux desktop that opens the
site's backups read-only, so you can take single files or folders out of them
without restoring a whole VM or project. An administrator adds it: `--desk` on a
KVM host, `add-desk.sh` on a Docker host
([deploy/restore-workstation/README.md](../deploy/restore-workstation/README.md)).

Nothing you do there can change a backup: the backups reach the desk read-only, and
every backup is opened read-only on top of that.

## 1. Connect

You need a **tunnel key** for the desk. An administrator issues it in the web
interface (**Agents → Operator access to the restore desks**) and gives you two
files: the key and a launcher, `connect-<desk>.bat`. Keep them together in a folder
of your own, and don't share the key: it is yours, and the page shows when it was
last used.

Double-click the launcher. It opens the tunnel, then Remote Desktop through it.
Sign in as **`desk`**, with the password your administrator gives you. When you
close Remote Desktop, the tunnel closes too.

## 2. Open the backup

On the desktop, open **Bootfact Backup Tool**: a menu you drive with the arrow
keys, Enter, and Esc to go back.

1. **Open a backup and browse its files.**
2. Pick the **machine** (a VM, or a Docker project).
3. Pick the **date**: newest first, each marked full or incremental. Pick the
   newest backup from before the file went wrong.

The backup opens and the file manager opens on it, laid out as the machine saw it:
`/etc`, `/home`, `/var` for Linux; `Users`, `Windows` for Windows; a Docker
project's volumes and files as folders. Opening takes a few seconds, longer for a
large Docker project, which the desk on a Docker host unpacks first. The last five
backups you opened are at the top of the menu next time.

## 3. Copy what you need

In the file manager, **right-click** the file or folder and choose **Copy to
scratch**. It goes to `/srv/scratch/restored/<backup>/`, never over an earlier copy.
*Open the scratch folder*, in the menu, shows what you copied.

## 4. Take it off the desk

The desk lets no file out through Remote Desktop: no drives, and files can't be
copied out with the clipboard (text can). Files leave by a **network share**:

1. In the file manager, press **Ctrl+L** and type the share's address, for example
   `smb://fileserver/restores`, then Enter.
2. Sign in with an account that may write there.
3. Copy the files from the scratch folder onto the share.

Which share to use, and who may read it, is your administrator's decision. Choose one
the files' owner can read and others can't.

## 5. Close up

* In the menu, **Close backups**. If it says a backup is **not fully closed**, a
  file manager window or a terminal is still inside it: close that, then close
  again.
* Delete what you copied from the scratch folder once it is delivered: it is a copy
  of someone's data.

## Be careful

* **Anyone signed in here reads everything** in an opened backup, including files
  the machine itself kept private (`/etc/shadow`, other people's home folders).
  Treat the desk, its password and your key accordingly.
* **A folder you can't open** in a Linux backup (`/root`, typically) is not damage:
  only that machine's root account could read it, and the file manager runs as
  `desk`. Restore the VM as a new one instead, from the web interface.
* **Encrypted disks** (BitLocker, LUKS) need their recovery key: ask your
  administrator.
* **Malware:** the desk scans every newest backup each night. A backup marked
  infected in the menu, or on the **Agents** page, is one to be careful with. Check
  a file before you hand it on, if it is a program or a document with macros.
