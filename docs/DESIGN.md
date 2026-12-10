# Design rules

The rules every part of Bootfact Backup is built to. Each one was settled once, and
new work follows it rather than arguing it again. How the pieces fit is in
[ARCHITECTURE.md](ARCHITECTURE.md); the manager-agent protocol in
[MANAGER-AGENT.md](MANAGER-AGENT.md).

## 1. To the manager, every agent is remote

The manager treats each agent as if it were in another datacenter, because it may
be. It reaches every agent over SSH at the agent's own routable address, with keys
that can each run one fixed command, and nothing manager-side depends on being on
the same host or the same network.

A network private to one host cannot reach past that host, so it carries only what
is truly local to it: an agent reading its own host's disks, and restoring back to
them.

*Known exception:* the KVM installer builds a manager and an agent together on one
host, and that manager reaches its agent over the host's private network. Each KVM
host therefore has its own manager for now; joining a host to an existing manager
is planned.

## 2. Every VM the project makes has a predictable size

The manager, an agent VM and a restore desk each have a size you can know before
installing, whatever they protect. So an **agent deployed as a VM never keeps
backups on a disk of its own**: they go to an NFS share, sized and grown on the NAS.
A backup disk inside the agent would have no right size (a 1 TB VM needs two or
three times that), could not be grown without a way into a sealed VM, and a thin
disk would quietly eat the host's storage.

An **agent running on hardware** (a Docker host, a physical machine) may keep
backups on its local storage: whoever runs it has root there and sizes it.

## 3. Every machine the project makes has a fixed address

An agent, a desk, the manager - and anything the project starts for a while, such
as a scan station - has a static address or a DHCP reservation, and whoever
installs it gives that address in the installer's configuration. A DHCP server is
never assumed: a site may have none, and a lease that lapses or moves is a machine
that drops off. Each first boot checks it got the address it was given. Short-lived
machines take theirs from a range the administrator sets aside, assigned
statically, never from a lease. The manager pins an agent by its address, and the
NAS export names it; an address that can move is a backup that can stop.

## 4. Every agent and desk VM has a storage card

Each agent VM and each restore desk VM the project makes gets a network card for
storage at install, whether a storage network is given or not. Without one, the
card is there with its link down and no address. Turning a storage network on later
connects that card and gives it its address, without a reinstall: the card, its
MAC and the VM's card order were fixed from the start.

The manager has none: its own backup is small, and the backups' bytes never pass
through it (rule 6).

## 5. Nothing calls home

No part of Bootfact contacts the project: no update feed, no usage report, no
licence check. Updates are installed by the administrator, and refused unless
signed by the pinned release key.

## 6. The manager sends intents, the agent decides

A job names a kind from a closed set, with parameters from a closed set per kind.
No field is ever run as a command, and the agent refuses any job outside its own
policy. Disk bytes never cross the link between manager and agent: it carries
decisions and evidence.

## 7. Unknown is a state, never a guess

A check that could not run is *not checked*, never *fine*. A job whose agent went
quiet is *lost*, not *failed*: it may still be copying. Nothing is recorded as done
without the evidence that it was.

## 8. Proof before trust

A backup is good when it has been shown to be: started and booted, or scanned clean,
or both. Retention never removes the newest backup proved good, whatever the count
says. A restored machine starts with its network unplugged.

## 9. Check everything before writing anything

A restore, an update or an install checks every input first (signatures, hashes,
versions, keys, addresses) and writes nothing until all of them pass.
TLS certificates are always verified, and pinned where the peer is known; the
checks are never switched off to make something work.

## 10. Least privilege, everywhere

The manager's API listens only on the manager itself. Each SSH key does one thing.
The restore desk reads the backups read-only. The web interface checks a role on
every change.

## 11. Settings are defaults, the configuration file is the record

Every threshold and schedule ships as a default the administrator can change. An
install with more than a handful of inputs can take them from a configuration file,
which then records what was installed.

## 12. Names say what a machine is

A site's name says what it protects; a machine's name says its role and the kind of
site it serves, so an alert, a hypervisor's inventory or a DNS list reads without a
key.

* **Sites** (the manager's names, upper case): `<ORG>-<KIND>[<n>]`, for example
  `ACME-HYV` or `ACME-VMW2`. KIND is three letters: `VMW` (vSphere), `HYV` (Hyper-V),
  `KVM` (libvirt), `PVE` (Proxmox), `DKR` (Docker), `WIN` (Windows computers), `LNX`
  (Linux computers); `n` only for a second site of the same kind.
* **Machines** (host and VM names, lower case, valid in DNS):
  `<org>-<kind>-<role>[<n>]`, the role `mgr` (the manager), `agt` (an agent) or
  `desk` (an Operator Desktop); a desk takes the kind it serves (`acme-hyv-desk`).
* **Test and lab** machines and sites start with `tst-` or `lab-`, so nothing of a
  test can be taken for production.

A site's name is its identity: its repository folders, its history, schedules,
proofs and offsite copies, and the desks' configuration all carry it. It is changed
only by a rename that moves all of them at once, never by editing it in one place.

## 13. Rigid by default, smart by choice

Out of the box, Bootfact does what its settings say and nothing it decides for
itself: fixed schedules and full days, checks and scans in a fixed order. An
administrator can read the plan and explain any night from it. Behaviour that
adapts - moving work between nights, reordering what does not fit, starting extra
machines to finish in time - is switched on by the administrator, per site, and
explains each decision it takes. Bootfact measures all the time and says, in the
daily overview, when switching it on would help and why; it never switches it on by
itself.

## 14. Central management stays inside

The manager controls every site: one administrator's session can change any
site's schedules and retention, start restores and delete sites. It is as
sensitive as the backups, so its web interface is reached only from the
administrators' own networks or through the organisation's VPN, never from the
internet, whatever its sign-in. A stronger sign-in, a second factor among them,
protects the networks it is on; it is never a reason to publish it. The guides say
so wherever the manager's access is described ([NETWORK.md](NETWORK.md),
[ADMIN-GUIDE.md](ADMIN-GUIDE.md)), and nothing in Bootfact offers a way to expose
it.
