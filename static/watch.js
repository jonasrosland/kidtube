// Plays live streams. Other videos play in Invidious's embed and need no script.
(function () {
  function initHls(video, src) {
    if (!video || !src) return;

    if (video.canPlayType("application/vnd.apple.mpegurl")) {
      video.src = src;
      return;
    }
    if (window.Hls && Hls.isSupported()) {
      const hls = new Hls();
      // Each reload makes the server run yt-dlp, so wait longer after every failure
      // (2 s, 4 s, ... up to a minute) and give up after 8 tries in a row.
      const MAX_RETRIES = 8;
      let retries = 0;
      let mediaRecovered = false;
      hls.on(Hls.Events.FRAG_LOADED, function () {
        retries = 0;
        mediaRecovered = false;
      });
      hls.loadSource(src);
      hls.attachMedia(video);
      hls.on(Hls.Events.ERROR, function (_, data) {
        if (!data.fatal) return;
        if (data.type === Hls.ErrorTypes.MEDIA_ERROR && !mediaRecovered) {
          mediaRecovered = true;
          hls.recoverMediaError();
          return;
        }
        if (data.type === Hls.ErrorTypes.NETWORK_ERROR && retries < MAX_RETRIES) {
          const delay = Math.min(60000, 2000 * Math.pow(2, retries));
          retries += 1;
          setTimeout(function () {
            hls.loadSource(src);
            hls.startLoad();
          }, delay);
          return;
        }
        hls.destroy();
        video.outerHTML =
          '<div class="player-error"><p>The live stream stopped. Try again in a little while.</p></div>';
      });
      return;
    }
    video.outerHTML =
      '<div class="player-error"><p>Live stream playback is not supported in this browser.</p></div>';
  }

  initHls(document.getElementById("player"), document.body.dataset.hlsUrl);
})();
