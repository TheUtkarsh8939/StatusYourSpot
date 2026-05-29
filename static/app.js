const cover = document.getElementById("cover");
const trackEl = document.getElementById("track");
const artistEl = document.getElementById("artist");
const progressFill = document.getElementById("progressFill");
const timeEl = document.getElementById("time");
const logoutBtn = document.getElementById("logoutBtn");
const slackLogoutBtn = document.getElementById("slackLogoutBtn");
const syncToggle = document.getElementById("syncToggle");

let lastPayload = null;

const formatTime = (ms) => {
  const totalSeconds = Math.floor(ms / 1000);
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = String(totalSeconds % 60).padStart(2, "0");
  return `${minutes}:${seconds}`;
};

const updateCard = (data) => {
  if (!data.is_playing) {
    trackEl.textContent = "Nothing playing";
    artistEl.textContent = "Open Spotify to start a track.";
    progressFill.style.width = "0%";
    timeEl.textContent = "--:--";
    cover.style.backgroundImage = "";
    return;
  }

  trackEl.textContent = data.track || "Unknown track";
  artistEl.textContent = `${data.artists || "Unknown artist"} • ${data.album || ""}`.trim();
  timeEl.textContent = `${formatTime(data.progress_ms)} / ${formatTime(data.duration_ms)}`;
  const pct = data.duration_ms ? (data.progress_ms / data.duration_ms) * 100 : 0;
  progressFill.style.width = `${pct}%`;
  if (data.cover) {
    cover.style.backgroundImage = `url(${data.cover})`;
  }
};

const syncSlackStatus = async (data) => {
  if (window.APP_SYNC_ENABLED !== true || window.APP_SLACK_CONNECTED !== true) {
    return;
  }
  const payload = {
    track: data.track || "",
    artists: data.artists || "",
    is_playing: Boolean(data.is_playing),
  };
  const samePayload = lastPayload && JSON.stringify(lastPayload) === JSON.stringify(payload);
  if (samePayload) {
    return;
  }
  lastPayload = payload;
  await fetch("/api/sync-slack", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
};

const fetchNowPlaying = async () => {
  try {
    const res = await fetch("/api/now-playing");
    if (res.status === 401) {
      trackEl.textContent = "Not connected";
      artistEl.textContent = "Sign in to see your live status.";
      return;
    }
    const data = await res.json();
    updateCard(data);
    await syncSlackStatus(data);
  } catch (err) {
    trackEl.textContent = "Connection issue";
    artistEl.textContent = "Check the server logs.";
  }
};

if (logoutBtn) {
  logoutBtn.addEventListener("click", async () => {
    await fetch("/logout", { method: "POST" });
    window.location.reload();
  });
}

if (slackLogoutBtn) {
  slackLogoutBtn.addEventListener("click", async () => {
    await fetch("/slack/logout", { method: "POST" });
    window.location.reload();
  });
}

if (syncToggle) {
  syncToggle.addEventListener("change", async (event) => {
    const enabled = event.target.checked;
    await fetch("/api/status-sync", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled }),
    });
    window.APP_SYNC_ENABLED = enabled;
    if (enabled && lastPayload) {
      await syncSlackStatus({
        track: lastPayload.track,
        artists: lastPayload.artists,
        is_playing: lastPayload.is_playing,
      });
    }
  });
}

if (window.APP_CONNECTED === true) {
  fetchNowPlaying();
  setInterval(fetchNowPlaying, 5000);
}
