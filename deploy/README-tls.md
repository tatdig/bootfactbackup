# TLS for the web frontend

`deploy/install-web.sh` generates a **self-signed** certificate and serves
HTTPS on 443, redirecting HTTP on 80. That is enough to get the appliance
running and to keep passwords off the wire, but every browser will warn until a
certificate the client trusts is installed.

## Files

| Path | Mode | Purpose |
|---|---|---|
| `/etc/pki/tls/certs/vmbackup-selfsigned.crt` | 0644 | Certificate |
| `/etc/pki/tls/private/vmbackup-selfsigned.key` | 0600 | Private key |

The vhost is `/etc/httpd/conf.d/vmbackup.conf`.

## Option 1 — install a real certificate

Replace the two files above and reload Apache. The vhost already points at
those paths, so nothing else changes:

```bash
install -m 0644 fullchain.pem /etc/pki/tls/certs/vmbackup-selfsigned.crt
install -m 0600 privkey.pem   /etc/pki/tls/private/vmbackup-selfsigned.key
systemctl reload httpd
```

If the certificate was issued for a different name, also update `ServerName`
in the vhost.

## Option 2 — trust the self-signed certificate internally

Distribute the public certificate to clients and have them trust it, or import
it into the browser's trust store:

```bash
scp /etc/pki/tls/certs/vmbackup-selfsigned.crt user@workstation:
```

On a Windows client, import it into *Trusted Root Certification Authorities*.
On Linux, copy it to `/etc/pki/ca-trust/source/anchors/` and run
`update-ca-trust`.

## Option 3 — reissue the self-signed certificate for the right name

The installer names it after `hostname -f`, which on a host with no DNS entry
may be just `localhost`. To regenerate it for a specific name:

```bash
rm -f /etc/pki/tls/certs/vmbackup-selfsigned.crt /etc/pki/tls/private/vmbackup-selfsigned.key
sudo VMBACKUP_SERVER_NAME=vmbackup.example.internal deploy/install-web.sh
```

The generated certificate includes `basicConstraints=CA:FALSE`,
`extendedKeyUsage=serverAuth` and a `subjectAltName` covering the server name,
the short hostname and `127.0.0.1`.

## Your organisation's own CAs (outgoing connections)

The other direction: what Bootfact connects *to* - an SMTP relay, an S3 endpoint,
a Zabbix or syslog server - may have a certificate from your organisation's own
CA. The manager, the agents and the Operator Desktops check certificates against
the operating system's trust store (Python's default context, curl, openssl), so
the answer is to put your CA there, never to turn checking off. One tool does it
on every Bootfact machine, Rocky/RHEL (`update-ca-trust`) and Debian/Ubuntu
(`update-ca-certificates`) alike:

```bash
sudo deploy/trust-ca.sh --plan full_chain.pem   # what it would trust; changes nothing
sudo deploy/trust-ca.sh full_chain.pem          # trust it
sudo deploy/trust-ca.sh --list                  # what Bootfact added
sudo deploy/trust-ca.sh --remove NAME           # take one out (or --all)
```

Give it the chain as your server sends it, or your root alone: only certificates
marked as CAs are taken (a server's own certificate is left out and said), each
is shown with its SHA-256 fingerprint first - compare it with what your PKI team
publishes - and a file holding a private key is refused.

**At install time**, every installer takes the file:

| Machine | How |
|---|---|
| Manager on a VM | `deploy/install.sh --ca-file FILE` |
| KVM appliance (all its VMs) | `bootfact-kvm-install.sh --ca-file FILE` |
| An agent set up by hand | `vmbackup-agent-init ... --ca-file FILE` |
| Operator Desktop VM | `install-desk.sh ... --ca-file FILE` |
| Manager in Docker | put the file in the `config` volume's `trusted-ca/` (`/etc/vmbackup/trusted-ca/` in the container); trusted at every start |
| Desk in Docker | put the file in the desk folder's `trusted-ca/` on the host (mounted as `/etc/bootfact-desk/trusted-ca/`) |

**For the whole fleet**, put the file in the manager's `/etc/vmbackup/trusted-ca/`.
Every update bundle then carries it, covered by the update signature, and
`deploy/update-agents.sh` makes each agent and desk trust exactly the CAs in that
folder: a file added there is trusted at the next update, a file removed is taken
off again. CAs added by hand on a machine (`trust-ca.sh FILE`) are never touched by
that. The Docker agent is the exception: it runs on a Docker host as an account
without sudo, so that host's trust store is its owner's to change.

The e-mail settings' "verify the certificate" switch exists for a relay nobody can
give a CA for; with your CA trusted, leave it on.

## HSTS is deliberately not enabled

`deploy/httpd/vmbackup.conf` does **not** send `Strict-Transport-Security`.
Pinning HTTPS for a certificate every browser rejects would lock operators out
of the appliance with no way back in short of clearing browser state. Add the
header once a trusted certificate is in place:

```apache
Header always set Strict-Transport-Security "max-age=31536000"
```

## Notes

- Only TLS 1.2 and 1.3 are offered; 1.0 and 1.1 are refused. TLS 1.2 is limited
  to forward-secret key exchange (ECDHE, DHE) with AES-GCM or ChaCha20-Poly1305
  (`SSLCipherSuite`); an upgrade adds the list to a vhost installed before it.
- The backend API is **not** exposed here. It stays bound to `127.0.0.1:8088`
  and is reached only by PHP over loopback. Do not add a `ProxyPass` for it.
- The `/var/log/httpd/vmbackup-*.log` files record web access separately from
  the main server logs.
