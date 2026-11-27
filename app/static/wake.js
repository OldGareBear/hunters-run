// The landing page reads nothing from the database, so the database may still be asleep.
// Wake it now, while the visitor reads, so signing up doesn't wait for it (app/wake.py).
// A script, not the page request: link previews and most crawlers don't run scripts.
(function () {
  try {
    if (navigator.sendBeacon) {
      navigator.sendBeacon("/wake");
    } else {
      fetch("/wake", { method: "POST", keepalive: true });
    }
  } catch (e) {
    // Waking early is only a head start; nothing depends on it.
  }
})();
