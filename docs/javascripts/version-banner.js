/**
 * Version banner wording. Material shows the "outdated" banner on every
 * version that is not "latest"; on /dev/ it says this is the unreleased docs
 * instead. Subscribing to document$ re-applies the wording after instant
 * navigation, which swaps the banner element without running inline scripts.
 * __md_scope is the absolute version root Material resolves once on first
 * load; unlike the base in #__config it stays correct across pages of
 * different depth.
 */
document$.subscribe(function () {
  var isDev = /\/dev\/$/.test(__md_scope.pathname);
  var previous = document.querySelector("[data-banner=previous]");
  var dev = document.querySelector("[data-banner=dev]");
  if (!previous || !dev) return;
  previous.hidden = isDev;
  dev.hidden = !isDev;
});
