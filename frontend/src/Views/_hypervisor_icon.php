<?php

/**
 * Partial: an agent's hypervisor as an icon, shown left of its name.
 *
 * Simple glyphs drawn for this UI, not the vendors' logos (those are
 * trademarks): two overlapping squares for vSphere (a VM on a host), a
 * four-pane window for Hyper-V, a processor chip for Proxmox/KVM, a server
 * with two drive bays for a plain KVM host (libvirt), a stack of
 * containers for Docker, a monitor for physical Windows computers, and a
 * question mark when the agent has not said.
 *
 * The shape tells the kinds apart and the colour helps, so the icon is never
 * the only carrier of meaning: it has `role="img"`, an `aria-label` and a
 * `title` naming the hypervisor, as the power icon does.
 *
 * @var mixed $hypervisor  the agent's declared hypervisor ("vmware", "hyperv", ...)
 */

$hvIconKind = \Vmbackup\Format::hypervisorKind($hypervisor ?? null);
$hvIconLabel = \Vmbackup\Format::hypervisorLabel($hypervisor ?? null);
?>
<svg class="hv-icon hv-icon-<?= e($hvIconKind) ?>"
     viewBox="0 0 24 24" width="24" height="24"
     fill="none" stroke="currentColor" stroke-width="2"
     stroke-linecap="round" stroke-linejoin="round"
     role="img" aria-label="<?= e($hvIconLabel) ?>">
  <title><?= e($hvIconLabel) ?></title>
<?php if ($hvIconKind === 'vmware'): ?>
  <rect x="3" y="3" width="12" height="12" rx="2"></rect>
  <rect x="9" y="9" width="12" height="12" rx="2"></rect>
<?php elseif ($hvIconKind === 'hyperv'): ?>
  <rect x="3" y="3" width="7" height="7" rx="1"></rect>
  <rect x="14" y="3" width="7" height="7" rx="1"></rect>
  <rect x="3" y="14" width="7" height="7" rx="1"></rect>
  <rect x="14" y="14" width="7" height="7" rx="1"></rect>
<?php elseif ($hvIconKind === 'kvm'): ?>
  <rect x="6" y="6" width="12" height="12" rx="2"></rect>
  <rect x="10" y="10" width="4" height="4"></rect>
  <path d="M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4"></path>
<?php elseif ($hvIconKind === 'libvirt'): ?>
  <rect x="3" y="4" width="18" height="7" rx="1.5"></rect>
  <rect x="3" y="13" width="18" height="7" rx="1.5"></rect>
  <path d="M7 7.5h.01M7 16.5h.01M11 7.5h6M11 16.5h6"></path>
<?php elseif ($hvIconKind === 'docker'): ?>
  <rect x="2.5" y="11" width="4" height="4"></rect>
  <rect x="10" y="11" width="4" height="4"></rect>
  <rect x="17.5" y="11" width="4" height="4"></rect>
  <rect x="6.25" y="4" width="4" height="4"></rect>
  <rect x="13.75" y="4" width="4" height="4"></rect>
  <path d="M2 19.5c3 2 17 2 20 0"></path>
<?php elseif ($hvIconKind === 'windows'): ?>
  <rect x="3" y="4" width="18" height="12" rx="2"></rect>
  <path d="M12 16v4M8 20h8"></path>
<?php else: ?>
  <circle cx="12" cy="12" r="9"></circle>
  <path d="M9.5 9.5a2.5 2.5 0 1 1 3.5 2.3c-.6.3-1 .9-1 1.6V14"></path>
  <line x1="12" y1="17.5" x2="12" y2="17.5"></line>
<?php endif; ?>
</svg>
<?php
unset($hvIconKind, $hvIconLabel);
?>
