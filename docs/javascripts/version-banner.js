/**
 * Version banner wording. Material shows the "outdated" banner on every
 * version that is not "latest"; on /dev/ it says this is the unreleased docs
 * instead. Subscribing to document$ re-applies the wording after instant
 * navigation, which swaps the banner element without running inline scripts.
 */
document$.subscribe(function () {
  var config = JSON.parse(document.getElementById("__config").textContent);
  var root = new URL(config.base, location.href).pathname;
  var isDev = /\/dev\/$/.test(root.replace(/\/?$/, "/"));
  var previous = document.querySelector("[data-banner=previous]");
  var dev = document.querySelector("[data-banner=dev]");
  if (!previous || !dev) return;
  previous.hidden = isDev;
  dev.hidden = !isDev;
});
