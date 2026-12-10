/**
 * Time zone detection, from the browser's own setting (no request, no cookie).
 *
 * Sign-in page: fills the form's hidden `tz` field, which the server stores as
 * the person's display zone only when none is set yet.
 * Profile page: offers a button that selects the browser's zone in the list.
 */
(function () {
  'use strict';

  var zone = '';
  try {
    zone = Intl.DateTimeFormat().resolvedOptions().timeZone || '';
  } catch (e) {
    zone = '';
  }
  if (!zone) {
    return;
  }

  var hidden = document.querySelector('input[name="tz"]');
  if (hidden && !hidden.value) {
    hidden.value = zone;
  }

  var select = document.getElementById('tz-select');
  var button = document.getElementById('tz-detect');
  var note = document.getElementById('tz-browser');
  if (select && button) {
    var known = false;
    for (var i = 0; i < select.options.length; i++) {
      if (select.options[i].value === zone) {
        known = true;
        break;
      }
    }
    if (known) {
      button.hidden = false;
      button.addEventListener('click', function () {
        select.value = zone;
      });
    }
    if (note) {
      note.textContent = '· this browser says ' + zone;
    }
  }
}());
