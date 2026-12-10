<?php

/**
 * Partial: a <details data-remember="NAME"> section stays as the person left it,
 * in this browser (localStorage), like the folded agents (_agent_collapse.php).
 * Include it right after the sections it governs: inline, so a closed section
 * does not flash open first; without script each opens as the page renders it.
 *
 * Only a closed section is recorded (an open one is the page's default), and a
 * section is opened however it was left when it shows a failed, degraded or
 * warning badge of its own - not one inside a nested <details>, such as the list
 * of retired and revoked keys, where a red "revoked" is history, not news.
 */
?>
<script>
(function () {
  'use strict';

  var STORAGE_KEY = 'bootfact.details.closed.v1';
  var WARNING = '.badge-failed, .badge-degraded, .badge-warning';

  function read() {
    try {
      var parsed = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || '{}');
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch (error) {
      return {};
    }
  }

  function write(state) {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    } catch (error) {
      // It still opens and closes for this page view.
    }
  }

  function warns(section) {
    var found = section.querySelectorAll(WARNING);
    for (var i = 0; i < found.length; i++) {
      var owner = found[i].parentNode;
      while (owner && owner.tagName !== 'DETAILS') {
        owner = owner.parentNode;
      }
      if (owner === section) {
        return true;
      }
    }
    return false;
  }

  var state = read();
  var sections = document.querySelectorAll('details[data-remember]');
  Array.prototype.forEach.call(sections, function (section) {
    var name = section.getAttribute('data-remember');
    if (state[name] === true) {
      if (warns(section)) {
        section.open = true;
        section.title = 'Open although you closed it: something here needs attention';
      } else {
        section.open = false;
      }
    }
    section.addEventListener('toggle', function () {
      state = read();
      if (section.open) {
        delete state[name];
      } else {
        state[name] = true;
      }
      write(state);
    });
  });
})();
</script>
