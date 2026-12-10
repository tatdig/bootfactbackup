# Network traffic map

Every connection Bootfact Backup makes: who opens it, to what, on which port,
and why. Use it to write firewall rules for a new site. Drafted 2026-10-22 from
the code and the other documents; the rows marked *unverified* still need a check
against a live site.

Two rules shape the whole map:

* **The manager opens every connection to the sites.** Nothing at a site needs to
  reach the manager, so a site needs no inbound rule from its own machines to the
  manager.
* **Each part talks only to what is beside it.** An agent reaches its own
  hypervisor, its own NAS export and its own computers, never another site's.
  Backups never cross between sites (docs/ADMIN-GUIDE.md §1).

## Between the manager and its sites

Bootfact uses a network path between the manager and each site; it does not
make one. For a site in another building or datacenter, that path is the
administrator's to provide, usually a **site-to-site VPN** between the
manager's network and the site's (the two routers or firewalls, WireGuard or
IPsec), or a private WAN. What the path must give:

* **The VPNs end on the routers, not on the manager.** With one tunnel from each
  site's router to the router at the manager's site (hub and spoke), the manager
  keeps one address and reaches every site through its default gateway; a new
  site is a tunnel and a route on the hub, nothing on the manager. A tunnel ending
  on the manager itself would give it an address per site.
* **No two sites on the same subnet.** The hub cannot route two sites that use
  the same range. Give each site its own range, or have the clashing
  site's router translate its network to a unique one (1:1 NAT); the manager then
  reaches that site's agent and desk at their translated addresses.
* **A tunnel need carry only the manager.** Its traffic selectors (WireGuard's
  `AllowedIPs`, IPsec's) can name the manager's one address on its side and the
  site's agent and desk on the other, so the two networks are not otherwise
  joined. The firewall rule is one way: the manager to each agent and desk on
  22/tcp, replies allowed; nothing at the site starts a connection to the
  manager's network. A WAN, MPLS or SD-WAN that already routes every office to
  every other needs only that rule.
* **The manager reaches each agent and each Operator Desktop on its SSH port**
  (22/tcp), at a fixed address. A desk on a Docker host is reached through its
  agent's. Nothing at a site connects to the manager, so the manager needs no
  inbound rule from the sites.
* **The manager's connections arrive from one fixed address.** Every key an agent
  or desk accepts names the address it may come from (`from=`), so a change of
  that address locks the manager out. A VPN without address translation is the
  simplest; through NAT, the keys must name the translated address, and it must
  not change.
* **Little traffic, and no backups.** Reports and jobs are small, every few
  minutes. The largest item is ClamAV's signatures, which the manager hands on to
  each desk and each KVM agent: about 115 MB the first time, then about 25 MB each
  time ClamAV publishes a newer daily database. Updates are a few MB. Backups stay
  on their site; an offsite copy goes from the agent to the storage provider
  directly.
* **Latency is not critical.** A site 27 ms away over a WireGuard site-to-site
  tunnel is what has been measured; nothing waits on a round trip per block.

When the path is down, a site keeps backing up: the agent holds its own copy of
its schedules and starts a missed capture itself (two hours after its slot), and
what it did reaches the manager when the path is back. Meanwhile the manager shows
the site's report as old and alarms on it.

**Not advised:** forwarding a site's SSH port from the internet. The keys are
forced to one command and pinned to the manager's address, but the port is still
open to everyone.

Operators reach a desk the same way: their PCs need a path to the desk's SSH port
for the remote-desktop tunnel (the Operator Desktops rows below).

## The manager

| From | To | Port | What for | Notes |
|---|---|---|---|---|
| Administrators' browsers | manager | 443/tcp (80 redirects to 443) | web interface | TLS 1.2 and 1.3 only (deploy/README-tls.md) |
| Manager | each agent | 22/tcp (SSH) | report fetch, jobs, malware signatures, journal copies, signed updates, log-forwarding pushes | every key is forced to one narrow command; no shell |
| Manager | each Operator Desktop | 22/tcp (SSH) | scan verdicts and allow-list, malware signatures, operator key list; on KVM, signed desk updates | each key forced to one command; no shell |
| Manager | ClamAV's servers (`database.clamav.net`) | 443/tcp | malware signatures (freshclam, every two hours) for its own weekly scan, its desks and its KVM agents | the manager hands them on over the SSH rows, so no other machine needs a way out to ClamAV |
| Manager | each NAS | 443/tcp | snapshot-task checks | read-only API user, certificate pinned |
| Manager | SMTP relay | 587/tcp (STARTTLS) or 465/tcp (TLS) | alert e-mail | as set in `notify.smtp` |
| Manager | webhook endpoint | 443/tcp | alerts to chat or ticketing | optional |
| Manager | LDAP / Active Directory | 636/tcp (LDAPS) | sign-in | optional; StartTLS on 389 is possible |
| Manager's Zabbix agent | Zabbix server | 10051/tcp | monitoring | optional; active checks |

The manager's API listens on 127.0.0.1:8088 only, for the web interface and the
Zabbix agent on the same machine. It needs no rule.

**Keep the web interface off the internet,** whatever its sign-in. The manager
is central management: one administrator's session can change every site's
schedules and retention, start restores and delete sites, so it is as sensitive
as the backups themselves. Allow 443/tcp to the manager from the administrators'
own networks only, let anyone away from them come in through your VPN, and never
forward the manager's port from the internet.

## A site's agent

| From | To | Port | What for | Notes |
|---|---|---|---|---|
| KVM agent | its KVM host | 22/tcp (SSH) | libvirt: inventory, backup jobs, boot checks, restores | one key, allowed only `virt-ssh-helper`, only from the agent's address on the private agent network |
| KVM agent | its KVM host | 10809-10818/tcp (NBD) | disk data, read from a backup job's export | on the private agent network, which the host fences: nothing else reaches the host from it |
| Agent | site NAS | 2049/tcp (NFS v4) | the site's backup share | the export admits this agent only |
| Agent | Backblaze B2 | 443/tcp | offsite copies (upload only) | where offsite copies are on |
| Agent | syslog server | 514/tcp or 514/udp | live log forwarding | optional (Settings, *Log forwarding*) |
| Agent, manager, desk | NTP servers | 123/udp | clock (job times, certificates) | each machine's own default servers (the install sets none); checked 2026-11-28 on a KVM install: all three synchronise over the site network, the manager with public pool servers, the agent and the desk with ntp.ubuntu.com. A site that blocks outbound NTP must point them at its own time server; an unsynchronised clock is a site problem |

## Operator Desktops

| From | To | Port | What for | Notes |
|---|---|---|---|---|
| Operator's PC | the desk (KVM: its LAN address; Docker: the Docker host) | 22/tcp on KVM, 2222/tcp on Docker (`--ssh-port`) | the tunnel to the desk's remote desktop | the tunnel key may forward only to the desk's own RDP port; RDP itself listens on the desk's 127.0.0.1 |
| KVM desk | its agent | 2049/tcp (NFS v4) | reading the backups | on the private agent network; the export is read-only and admits the desk's address alone. On Docker the backups are a read-only volume: no network |
| Desk | a file share | 445/tcp (SMB) | delivering files copied out of a backup | the share you choose: the way meant for files. The desk filters nothing outbound itself; to make this the only way, allow only these rows at your firewall (and DNS) |
| Desk | the offsite bucket | 443/tcp | fetching an offsite copy | with a read-only key the operator brings |
| Desk | ClamAV mirrors | 443/tcp | malware signature updates (freshclam) | only until the manager first sends the desk its signatures (within two hours of the desk being added); then freshclam is off on the desk |

## Not on this map yet

* The **Docker agent** runs on the Docker host itself, so it reaches its projects
  locally; its NAS and manager rows are the agent rows above. *Unverified* beyond
  that.
* **DNS** to the site's own resolvers, from every machine.
* Each machine's operating-system updates (package mirrors), which are outside
  Bootfact.
