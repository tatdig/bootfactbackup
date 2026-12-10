<?php

/**
 * Partial: collapsible datacenter and cluster groups.
 *
 * Included immediately after the VM table so it runs during parsing, before the
 * first paint. That is the whole reason it is inline: a deferred script runs
 * after the document is parsed and may run after the browser has already
 * painted — the groups would visibly flash open and then collapse. There is no Content-Security-Policy on these
 * pages today; if one is added, this script needs a nonce or a hash.
 *
 * The state is per browser, in localStorage. It survives sign-out and return
 * visits, but it does not follow a user to another machine, and it is shared by
 * anyone using the same browser profile.
 *
 * A group is expanded unless it is recorded as collapsed, so clearing the key —
 * which is what untoggling does — restores the default rather than storing a
 * second "expanded" value that could drift out of step.
 *
 * @var array<int, array<string, mixed>> $vms  (context only; not used here)
 */
?>
<script>
(function () {
  'use strict';

  var STORAGE_KEY = 'vmbackup.groups.v1';
  var table = document.querySelector('table[data-grouping]');
  if (!table) {
    return;
  }

  function read() {
    try {
      var raw = window.localStorage.getItem(STORAGE_KEY);
      var parsed = raw ? JSON.parse(raw) : null;
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch (error) {
      // Private mode, storage disabled, or corrupt JSON: start expanded rather
      // than failing to render the page's content.
      return {};
    }
  }

  function write(state) {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    } catch (error) {
      // Nothing to do; the toggle still works for this page view.
    }
  }

  var state = read();

  function toggleFor(row) {
    return row.querySelector('.group-toggle');
  }

  function apply() {
    var bodies = table.tBodies;

    for (var b = 0; b < bodies.length; b++) {
      var rows = bodies[b].rows;
      var datacenterCollapsed = false;
      var clusterCollapsed = false;

      for (var i = 0; i < rows.length; i++) {
        var row = rows[i];

        if (row.classList.contains('group-dc')) {
          var dcButton = toggleFor(row);
          datacenterCollapsed = !!state[dcButton.getAttribute('data-group-key')];
          dcButton.setAttribute('aria-expanded', datacenterCollapsed ? 'false' : 'true');
          continue; // the header itself stays visible
        }

        if (row.classList.contains('group-cluster')) {
          var clusterButton = toggleFor(row);
          // Read the cluster's own state even while its datacenter is collapsed,
          // so expanding the datacenter restores the clusters exactly as they
          // were rather than resetting them.
          clusterCollapsed = !!state[clusterButton.getAttribute('data-group-key')];
          clusterButton.setAttribute('aria-expanded', clusterCollapsed ? 'false' : 'true');
          row.hidden = datacenterCollapsed;
          continue;
        }

        row.hidden = datacenterCollapsed || clusterCollapsed;
      }
    }
  }

  table.addEventListener('click', function (event) {
    var button = event.target.closest ? event.target.closest('.group-toggle') : null;
    if (!button || !table.contains(button)) {
      return;
    }

    var key = button.getAttribute('data-group-key');
    if (state[key]) {
      delete state[key];
    } else {
      state[key] = true;
    }

    write(state);
    apply();
  });

  apply();
})();
</script>
