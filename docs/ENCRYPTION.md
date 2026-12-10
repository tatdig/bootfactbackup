# Encryption

What Bootfact Backup encrypts, what it does not, and the one key pair that opens
everything it seals. Passwords, tokens and the keys that let machines and people
connect are in [AUTHENTICATION.md](AUTHENTICATION.md).

## What is encrypted, and what is not

| What | Encrypted | How |
|---|---|---|
| **Offsite copies** | yes, on the agent, before they leave the site | to your secrets certificate (below); the agent that writes them cannot read them back |
| **The manager's own backup**: its credentials, and the web interface's accounts and audit log | yes | sealed to your secrets certificate |
| The manager's own backup: its history database and `config.yaml` | no | the configuration names secret files but holds no secret values |
| **A Docker manager's backup** (`deploy/container/backup.sh`) | **no** | one file, readable by root only, holding the manager's private keys, tokens and database passwords as they are (below) |
| **Backups on the site's storage** | **no** | they are stored as they were read. Use the NAS's or the disk's own encryption if you need it today |
| Secret files on each machine (`/etc/vmbackup/…`) | no | readable by root only; the machine's disk is as protected as you make it |
| Manager ↔ agent and desk | yes | SSH |
| Browsers ↔ the web interface | yes | HTTPS, TLS 1.2 and 1.3 only |
| Operators ↔ a desk's remote desktop | yes | inside the operator's SSH tunnel; the remote desktop itself listens on the desk only |
| Agent ↔ offsite storage | yes, twice | HTTPS, carrying copies already encrypted |
| Agent and desk ↔ the site's storage (NFS) | **no** | NFS as the sites run it is not encrypted: keep it on the site's own network, or a storage network of its own |

## The secrets key pair

One certificate and its private key. Everything Bootfact seals is sealed to the
certificate, and only the private key opens it.

* **Made by you**, on a computer of your own, with `openssl`:
  [kvm/INSTALL.md](kvm/INSTALL.md), step 3 (as part of a KVM install), or
  [OFFSITE.md](OFFSITE.md), section 2.
* **The certificate** is on the manager, `/etc/vmbackup/secrets-recipient.crt`. It
  is not secret: it can seal, not open. A KVM install puts the one given with
  `--manager-backup-recipient` there.
* **The private key is kept by you only**, never on a Bootfact machine: in at
  least two places (a password manager, and an offline copy in a safe), and its
  passphrase, if it has one, stored apart from it.
* **It opens:** the manager's own backup, to rebuild a lost manager
  (`--restore-manager --manager-backup-key`), and offsite copies, on an Operator
  Desktop when you fetch one (it is pasted there, used in memory and wiped when
  the fetch ends).
* **If it is lost**, nothing sealed to it can be opened again, by you or by
  anyone. Make a new pair and put the new certificate in place: what is written
  from then on can be opened with the new key, nothing before.
* **One certificate, both uses.** The manager's backup and the offsite copies are
  sealed to the same file. If you put a different certificate there, both are
  sealed to the new one from then on: keep every private key that something was
  sealed to, for as long as that something is kept.
* **Test it** now and then: fetch something from the offsite copies
  ([OFFSITE.md](OFFSITE.md), section 6). A key that has never opened anything is
  not known to work.

## How an offsite copy is sealed

Each object the agent uploads has a key of its own, 64 random bytes: 32 to
encrypt, 32 to authenticate. The object is the data, compressed, then encrypted
with AES-256-CTR, then authenticated with HMAC-SHA256 over everything before it
(encrypt-then-MAC). The 64-byte key travels at the head of the object, encrypted
to the certificate with RSA-OAEP (SHA-256). Only a sparse disk's data regions are
sent; its empty space comes back as empty space.

Each copied backup also has an `index.json`, in the clear: which objects make it
up, their sizes and the SHA-256 of each one's plain content. It is how the copy is
checked; it holds nothing of the backup's content, but it does name the machine
and the time of the backup.

A copy fetched back is checked twice: the HMAC before anything is decrypted, and
the plain content against the digests recorded when the backup was taken.

## How the manager's own backup is sealed

Each night's manager backup holds the history database and the configuration in
the clear, and one encrypted file, `secrets.tar.cms`: the credentials and the web
interface's accounts and audit log, sealed with `openssl cms` (AES-256) to the
certificate. The backup's `manifest.json` names the certificate by its SHA-256
fingerprint, so the right private key can be found years later, and its `README`
says how to open the file.

## A Docker manager's backup

A manager running in Docker is backed up differently: `deploy/container/backup.sh`
copies its volumes and its folder into one file ([DOCKER.md](DOCKER.md), *Back up
the manager*). That file is **not encrypted**: it holds the keys the manager reaches
its agents with, its tokens, its database passwords and its accounts, as they are.
It is written readable by root only. Keep it somewhere as safe as the manager
itself, on another machine, and encrypt it there if it leaves your hands (an
encrypted disk or share, or your own backup tool's encryption). Anyone who reads it
can act as the manager towards its agents.

## The web certificate

The manager makes a self-signed certificate at install; its private key is
`/etc/pki/tls/private/vmbackup-selfsigned.key`, readable by root only. Browsers
warn about it until you replace it with one from your own certificate authority
or a public one (`deploy/README-tls.md`).
