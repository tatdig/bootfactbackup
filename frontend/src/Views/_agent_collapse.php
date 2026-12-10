<?php

/**
 * Partial: each agent on the Agents page folds to its first row (its name, state
 * and figures), and the page remembers which are folded.
 *
 * Inline, right after the table, for the reason _vm_grouping.php gives: it runs
 * before the first paint, so a folded agent does not flash open first. No
 * Content-Security-Policy on these pages today; if one is added, this needs a
 * nonce or a hash.
 *
 * Per browser, in localStorage: it survives signing out and coming back, not a
 * move to another machine. An agent is shown unless recorded as folded, so one
 * added later appears unfolded, and without script every agent is shown and no
 * toggle appears (the buttons start hidden).
 *
 * A fold must never hide a warning: an agent is shown,
 * however it was left, when any of its folded rows carries a failed, degraded or
 * warning badge - read from the page as rendered, so a warning added to the page
 * later is covered without a list to keep - or when the view marked it
 * (data-attention: not active or frozen, a failed boot check, an overdue VM, a
 * bad host, an error). The saved choice is kept, and applies again once the
 * agent is well; its toggle then says why it is open.
 */
?>
<script>
(function () {
  'use strict';

  var STORAGE_KEY = 'bootfact.agents.folded.v1';
  var blocks = document.querySelectorAll('tbody.agent-block[data-agent]');
  if (!blocks.length) {
    return;
  }

  function read() {
    try {
      var parsed = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || '{}');
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch (error) {
      return {};   // private mode, storage off, or a damaged value: all shown
    }
  }

  function write(state) {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    } catch (error) {
      // The fold still works for this page view.
    }
  }

  var state = read();
  var WARNING = '.badge-failed, .badge-degraded, .badge-warning';

  // Whether folding would hide something wrong: a warning in any row past the first.
  function needsAttention(block) {
    if (block.getAttribute('data-attention') === '1') {
      return true;
    }
    for (var i = 1; i < block.rows.length; i++) {
      if (block.rows[i].querySelector(WARNING)) {
        return true;
      }
    }
    return false;
  }

  function show(block, folded) {
    block.classList.toggle('folded', folded);
    var toggle = block.querySelector('.agent-toggle');
    if (toggle) {
      toggle.setAttribute('aria-expanded', folded ? 'false' : 'true');
    }
  }

  Array.prototype.forEach.call(blocks, function (block) {
    var name = block.getAttribute('data-agent');
    var toggle = block.querySelector('.agent-toggle');
    if (!toggle) {
      return;
    }
    toggle.hidden = false;
    var attention = needsAttention(block);
    if (attention && state[name] === true) {
      toggle.title = 'Shown although you folded it: something here needs attention';
      block.classList.add('attention');
    }
    show(block, state[name] === true && !attention);
    toggle.addEventListener('click', function () {
      var folded = !block.classList.contains('folded');
      show(block, folded);
      state = read();
      if (folded) {
        state[name] = true;
      } else {
        delete state[name];   // the default, not a second value to drift
      }
      write(state);
    });
  });
})();
</script>
